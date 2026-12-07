"""A neutral example site for every test: Sherlock ships with no site
configured, so tests set the KB repo, graph URLs and node-id prefix here."""

from __future__ import annotations

import re

import pytest

from sherlock.agent import prefetch
from sherlock.sources import github_tokens, graphs, kb


@pytest.fixture(autouse=True)
def example_site(monkeypatch):
    monkeypatch.setattr(kb, "KB_REPO", "example-org/kb")
    monkeypatch.setattr(graphs, "EXPLORER_GRAPH_URL", "https://systems.example.org/graph.json")
    monkeypatch.setattr(graphs, "EXPLORER_PAGE_URL", "https://systems.example.org/explorer")
    monkeypatch.setattr(graphs, "CODE_GRAPH_URL", "https://systems.example.org/org-graph.json")
    monkeypatch.setattr(graphs, "CODE_GRAPH_SOURCE_URL",
                        "https://github.com/example-org/systems/blob/HEAD/generated/org")
    monkeypatch.setattr(prefetch, "_PREFIX_RE", re.compile(r"^(acme)[-_]"))
    monkeypatch.setattr(graphs, "_teams", {})
    monkeypatch.setattr(graphs, "_last_good", {})
    monkeypatch.setattr(graphs, "TEAM_GRAPHS_DIR", "")
    monkeypatch.setattr(graphs, "TEAM_GRAPHS_FILE", "")
    monkeypatch.setattr(graphs, "_team_file_problems", [])
    monkeypatch.setattr(github_tokens, "GITHUB_TOKEN", "")
    monkeypatch.setattr(github_tokens, "GITHUB_TOKENS_DIR", "")
    monkeypatch.setattr(github_tokens, "_seen", {})
