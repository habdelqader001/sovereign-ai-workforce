# Architecture

[Back to the documentation](README.md)

```
            control plane (may reach the internet, read-only)        data plane (offline)
          ┌──────────────────────────────────────────────┐   ┌──────────────────────────────────┐
 operator │ api/  ui/         authenticated API+dashboard │   │ inference/  vLLM container with  │
 ───────► │ discovery/        model discovery             │   │   no network, API on a socket    │
          │ cookbooks/        sources → evidence → profile│   │ sandbox/    throwaway containers │
          │ model_registry/   state machine + approvals   │   │   with no network                │
          │ evaluation/       benchmarks, recommendations │   │ orchestrator/ plan → agent loop  │
          └──────────────────────────────────────────────┘   │   → policy gate → verification   │
                         prompt_adapters/  compiles policy + role + model profile                 │
                                                             └──────────────────────────────────┘
```

| Module | Responsibility |
| --- | --- |
| `cookbooks/` | Fetch authoritative sources (allowlisted hosts only), snapshot them with URL, revision and SHA-256, execute the chat template in a sandboxed Jinja environment, extract a typed `ModelPromptProfile` with field-level evidence, flag injection patterns. |
| `prompt_adapters/` | Compile organisation policy → agent role → model profile → task into messages and request parameters the model supports. Live validation tests for each profile. |
| `inference/` | Turn an NVIDIA recipe into an auditable runtime spec, estimate unified-memory fit, start/stop/switch one model at a time, OpenAI-compatible client. |
| `model_registry/` | Models, immutable revisions, states, transitions, approvals, versioned profiles, explainable router. |
| `orchestrator/` | Planner, bounded agent loop, deterministic policy gate for every tool call, verification pack, optional self-correction rounds, job audit trail. `adaptive.py` chooses the execution path, `engine.py` runs it, `shared.py` holds what the agents of a run have read and computed, `validation.py` has the program checks. |
| `agent_memory/` | The notes agents keep between runs: the store with its checks and change log, and what one run may do with it. Words in common decide what is recalled; no model and no network are involved. |
| `sandbox/` | Typed tools and the restricted Docker runner. |
| `abilities/` | Tools the sandbox can be given: the catalog with pinned versions, adding and removing them, the question a run puts, and a run's own container for tools it writes itself. |
| `desktop/` | Computer use (off by default): a throwaway desktop for a run, its rules, its only way out and its record. See [Computer use](computer-use.md). |
| `ingest/` | Reading the documents of a run: `box/` is the only code that parses a file's bytes and runs in the parser sandbox (type detection, readers for PDF, Office, pictures, archives, standard library only); beside it the code that checks what the sandbox wrote, reads pictures with the model, and builds the search index. |
| `discovery/` | `engine.py` finds models by name or need in every source and assesses each (`provenance.py`: publisher, origin, license, files, engine); `names.py` resolves names, `advisor.py` weighs published evidence (`evidence.py`), `scout.py` scans for what is new. A new source is one class in `engine.SOURCES`. Never installs. |
| `evaluation/` | 30 synthetic cases, deterministic graders, metrics, promotion gates, recommendations. |
| `api/`, `ui/` | FastAPI service and a single-file dashboard (no external requests). The file is generated: see [Development](development.md). |
| `sysadmin/` | The AI System Assistant: rules for every command, the runner, conversations and the command log. |
| `gateway/` | Runs on the operator's own computer, not on the Spark: finds Sparks, signs in over SSH, keeps the API keys in the keychain (on Windows: Credential Manager) and serves the dashboard on `localhost:8780`. Standard library only. See [Connecting](connecting.md). |

Task content, documents and prompts never leave the machine. The control plane only issues
read-only GETs for public documentation and metadata to the hosts in `config/trusted_sources.yaml`.

## Storage

| Path | Contents |
| --- | --- |
| `config/` | settings, organisation policy and role prompts, shortlist, trusted sources |
| `src/asaw/` | the service |
| `data/synthetic/` | fictional business documents; `expected/` is the held-out answer key |
| `data/uploads/` (mode 700) | files uploaded from the dashboard, one folder per upload, with `.names.jsonl` (the name each came with) |
| `var/jobs/<id>/data/` | a run's documents (hard links to an upload, or copies), `_extracted/` (a folder per document with what was read of it; `.manifest.json`, the list; `.index.sqlite`, the search index), `_tree/` (the original folder tree, for code) |
| `var/ingest-cache/` | what a parser read of a file, by its content and kind, for the next run (`ingest.cache.max_gb`) |
| `reports/` | made on each machine, not in the repository: `cookbooks/` (per-model evidence), `generated/` (benchmarks) |
| `var/` (ignored by git) | `asaw.sqlite` (registry, runs, and the agent memory with its change log in the tables `memory_notes` and `memory_log`), cookbook snapshots, fetch cache, job folders with traces and artifacts |
| `logs/` (ignored by git) | `asaw.jsonl` structured log, API log, last inference container log |
| `.env` (mode 600, ignored) | API token, approver token, inference key |
| `~/.cache/huggingface/hub` | model weights (shared cache, read-only inside the container) |
| `var/run/` (mode 700) | the model API's Unix socket, and nothing else |
| Docker: `asaw-engine-home` | the model account's home: the image's prebuilt caches plus compiled kernels and autotune results |
| Docker: `asaw-engine-cache` | autotune results from before the model ran as a non-root account; still used if `user` is emptied |

## API

All `/api/*` routes need `Authorization: Bearer $ASAW_API_TOKEN`. Interactive docs: `/api/docs`.

| Route | Purpose |
| --- | --- |
| `GET /healthz` | liveness (no auth) |
| `GET /api/system` | active and loaded model, memory, disk, pending approvals |
| `GET /api/models`, `GET /api/models/detail?model=` | registry |
| `POST /api/models/{document,check,validate,benchmark,request-approval}` | autonomous steps |
| `POST /api/models/{stage,approve,activate,reject}`, `POST /api/rollback` | human-only, need `X-Approver-Token` |
| `POST /api/models/load` (`{"model": "..."}`; without a name the production model), `POST /api/models/unload` | load a staged or later model, or free the memory; refused with 409 and the reason while a run, an evaluation or a benchmark has the GPU |
| `POST /api/discovery/scan`, `POST /api/discovery/add` (one model by name: `{"name": "DeepSeek-V4.1-Flash"}`), `POST /api/discovery/recommend` (models for a described use case: `{"need": "read scanned invoices"}`), `GET /api/discovery/scans` (the last five scans and the last ten searches) | model scout |
| `GET /api/cookbooks?model=`, `GET /api/profiles?model=`, `/api/profiles/{diff,tests,prompt}` | evidence and profiles |
| `POST /api/jobs` (with your own objective also `"self_correction": 0-3` and `"memory": "off"`, `"read"` or `"read_write"`, and `"execution_mode": "auto"`, `"fast"`, `"standard"` or `"deep"`, and `"desktop": {"sites": ["erp.example.com"]}`), `GET /api/jobs/{id}`, `POST /api/jobs/{id}/cancel`, `GET /api/jobs/{id}/artifacts/{name}`, `GET /api/jobs/{id}/desktop` (its steps and the question that waits), `GET /api/jobs/{id}/desktop/{step}` (the picture), `POST /api/jobs/{id}/desktop/allow` (needs `X-Approver-Token`), `POST /api/jobs/{id}/desktop/refuse`, `POST /api/jobs/{id}/delete` (needs `X-Approver-Token`), `GET /api/deleted-jobs` | jobs |
| `GET /api/assistant`, `POST /api/assistant/messages`, `GET /api/assistant/conversations/{id}` (also `/stop`, `/revoke`, `/delete`), `POST /api/assistant/commands/{id}/run` (needs `X-Approver-Token`), `POST /api/assistant/commands/{id}/decline`, `POST /api/assistant/conversations/{id}/screen`, `POST /api/assistant/conversations/{id}/full-control` and `POST /api/assistant/screen/setup` (both need `X-Approver-Token`), `GET /api/assistant/log` | the AI System Assistant |
| `GET /api/memory` (notes, counts, limits), `POST /api/memory` (add a note: `{"text": "...", "topic": "..."}`), `GET /api/memory/{id}`, `POST /api/memory/{id}` (edit, or `{"status": "active"}` / `{"status": "disabled"}`; "active" also releases a note that was held back), `POST /api/memory/{id}/delete`, `GET /api/memory/recall?q=` (what a run would be given for a text), `GET /api/memory/log` | the agent memory |
| `GET /api/uploads` (limits, room on the disk, what this Spark can read), `POST /api/uploads` (new upload), `POST /api/uploads/{id}/files?name=&size=` (a file, or its first part, as the raw body; `name` may be a path in a folder), `POST /api/uploads/{id}/files/{stored}/parts?offset=&size=` (the next part), `GET /api/uploads/{id}/files/{stored}` (how much arrived), `GET /api/uploads/{id}`, `POST /api/uploads/{id}/discard` | files for a job; name the upload's folder as `documents` in `POST /api/jobs` |
| `GET /api/benchmarks`, `GET /api/recommendations`, `GET /api/approvals`, `POST /api/approvals/{id}/decide` | evaluation and approvals |
