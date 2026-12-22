"""Shared fixtures. Unit tests use a throwaway database and never touch the network or the model."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    from asaw import config, db
    monkeypatch.setenv("ASAW_DB", str(tmp_path / "test.sqlite"))
    monkeypatch.setenv("ASAW_API_TOKEN", "test-api-token")
    monkeypatch.setenv("ASAW_APPROVER_TOKEN", "test-approver-token")
    monkeypatch.setenv("ASAW_NO_FILE_LOG", "1")        # simulated events must not land in the deployment's log
    config.reset_settings_cache()
    db.reset_for_tests()
    yield
    db.reset_for_tests()


@pytest.fixture
def qwen_template() -> str:
    return (FIXTURES / "qwen38_nvfp4_chat_template.jinja").read_text()


@pytest.fixture
def qwen_bundle(qwen_template):
    """A SourceBundle assembled from fixtures: no network involved."""
    from asaw.cookbooks.sources import SourceBundle
    from asaw.schemas import SourceRecord
    recipe = json.loads((FIXTURES / "nvidia_recipe_qwen38_spark_128gb.json").read_text())
    bundle = SourceBundle(model_id="nvidia/Qwen3.8-27B-NVFP4", revision="482ca0f3832238542f8f5295dde86b5f22711d80")
    bundle.hub = {"sha": bundle.revision, "tags": ["safetensors", "qwen3_5"], "pipeline_tag": "text-generation",
                  "cardData": {"license": "apache-2.0", "base_model": ["Qwen/Qwen3.8-27B"]},
                  "siblings": [{"rfilename": "model-00001-of-00003.safetensors", "size": 9_970_000_000}]}
    bundle.files = {
        "README.md": (FIXTURES / "qwen38_nvfp4_README.md").read_text(),
        "chat_template.jinja": qwen_template,
        "generation_config.json": (FIXTURES / "qwen38_generation_config.json").read_text(),
        "tokenizer_config.json": (FIXTURES / "qwen38_tokenizer_config.json").read_text(),
        "config.json": json.dumps({"architectures": ["Qwen3_5ForConditionalGeneration"], "vision_config": {},
                                   "text_config": {"max_position_embeddings": 262144},
                                   "quantization_config": {"quant_method": "modelopt", "quant_algo": "MIXED_PRECISION"}}),
    }
    bundle.base_files = {"README.md": "- Thinking Mode: `temperature=1.0`, `top_p=0.95`, `top_k=20`, `min_p=0.0`, `presence_penalty=0.0`, `repetition_penalty=1.0`\n"
                                      "- Instruct (or non-thinking) mode: `temperature=0.7`, `top_p=0.80`, `top_k=20`, `min_p=0.0`, `presence_penalty=1.5`, `repetition_penalty=1.0`\n"
                                      'extra_body={"chat_template_kwargs": {"enable_thinking": False}}\n'}
    bundle.recipe = recipe
    bundle.recipes_commit = "bb515086841e7a81e7d51925561338e7dee35023"
    bundle.recipe_perf = {"software": {"model_revision": bundle.revision,
                                       "runtime_revision": "sha256:cb38bbefdbc3e9fe045f931dd72cbd58cd48985c7e09916bcc6c15c10f39b929"}}
    bundle.backend_docs = {
        "backend:vllm:tool_calling.md": "Flags: `--tool-call-parser qwen3_xml`\n",
        "backend:vllm:reasoning_outputs.md": "`reasoning` used to be called `reasoning_content`.\n",
        "backend:vllm:structured_outputs.md": "extra_body={\"structured_outputs\": {\"choice\": [\"a\"]}}\n",
    }
    for key, kind in (("hub:model_info", "hub_metadata"), ("repo:chat_template.jinja", "chat_template"),
                      ("repo:README.md", "model_card"), (f"nvidia:recipe:{recipe['id']}", "hardware_recipe")):
        bundle.records.append(SourceRecord(key=key, url="https://example.invalid/" + key, kind=kind, trust="official",
                                           fetched_at="2026-11-30T00:00:00Z", status="fetched", sha256="0" * 64))
    return bundle


@pytest.fixture
def qwen_profile(qwen_bundle):
    from asaw.cookbooks.extractor import build_profile
    return build_profile(qwen_bundle, "planner")


def docker_image_present(image: str) -> bool:
    try:
        return subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0
    except OSError:
        return False


def endpoint_ready() -> bool:
    try:
        from asaw.config import settings
        from asaw.inference.client import InferenceClient
        settings()
        return bool(os.environ.get("ASAW_VLLM_API_KEY")) and InferenceClient().health()
    except Exception:
        return False
