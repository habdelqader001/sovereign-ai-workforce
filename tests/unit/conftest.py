"""Unit tests never write into the deployment.

The shared fixtures already give every test a throwaway database and keep its events out of the
deployment's log. Job folders, caches and locks live under the settings' `var_dir`, so unit tests get
a throwaway one as well. Integration tests keep the real folder: they exercise the
deployment itself.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolated_var(tmp_path, monkeypatch):
    from asaw import config
    var = tmp_path / "var"

    def var_dir(self):
        var.mkdir(parents=True, exist_ok=True)
        return var

    monkeypatch.setattr(config.Settings, "var_dir", property(var_dir))      # on the class, so a settings reload keeps it
    return var


@pytest.fixture(autouse=True)
def parsers_as_a_process(monkeypatch):
    """Unit tests run the document parsers as a plain child process: quick, and no Docker needed.
    (The container is exercised by one test of its own, where Docker and the sandbox image are there.)"""
    from asaw.ingest import toolbox
    monkeypatch.setattr(toolbox, "isolation", lambda: "process")
    toolbox._probe_cache.clear()
    yield
    toolbox._probe_cache.clear()
