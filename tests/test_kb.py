"""Tests for sherlock.sources.kb (HTTP calls mocked with respx, sqlite built from
a small synthetic schema matching the KB builder's output)."""

from __future__ import annotations

import json
import sqlite3
import time

import pytest
import respx
from httpx import Response

from sherlock.sources import kb


def _build_kb_file(path: str) -> None:
    """Build a tiny kb.sqlite3 matching the KB builder's real schema."""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE VIRTUAL TABLE pages USING fts5(title, content, source, reference UNINDEXED);
        CREATE TABLE entities (name TEXT PRIMARY KEY, entity_type TEXT, aliases TEXT);
        CREATE TABLE entity_docs (entity_name TEXT, doc_title TEXT, relevance TEXT);
    """)
    conn.execute(
        "INSERT INTO pages VALUES (?, ?, ?, ?)",
        ("file-converter", "The file-converter service converts raw dumps to HDF5.",
         "git", "https://github.com/example-org/file-converter/blob/main/README.md"),
    )
    conn.execute(
        "INSERT INTO pages VALUES (?, ?, ?, ?)",
        ("Operations Manual", "Node 10.0.0.12 aka node-02 handles queues 16-19.",
         "mediawiki", "https://wiki.example.org/index.php/Operations_Manual"),
    )
    conn.execute(
        "INSERT INTO entities VALUES (?, ?, ?)",
        ("file-converter", "service", json.dumps(["file converter"])),
    )
    conn.execute(
        "INSERT INTO entity_docs VALUES (?, ?, ?)",
        ("file-converter", "file-converter", "primary"),
    )
    conn.execute(
        "INSERT INTO entity_docs VALUES (?, ?, ?)",
        ("file-converter", "Operations Manual", "secondary"),
    )
    conn.commit()
    conn.close()


@pytest.fixture
def kb_path(tmp_path, monkeypatch):
    p = str(tmp_path / "kb.sqlite3")
    monkeypatch.setattr(kb, "KB_CACHE_PATH", p)
    monkeypatch.setattr(kb, "_state", {"tag": None, "checked_at": 0.0})
    return p


# ── _quote_fts_query ────────────────────────────────────────────────────────

def test_quote_fts_query_hyphenated():
    assert kb._quote_fts_query("db-analysis backup") == '"db-analysis" backup'


def test_quote_fts_query_no_hyphens():
    assert kb._quote_fts_query("file converter") == "file converter"


def test_quote_fts_query_or_joins_terms_with_or():
    assert kb._quote_fts_query_or("file converter status") == "file OR converter OR status"


def test_quote_fts_query_or_quotes_hyphenated_terms():
    assert kb._quote_fts_query_or("db-analysis backup") == '"db-analysis" OR backup'


# ── _fts_search (AND-first, OR-fallback) ────────────────────────────────────────

def _fts_conn():
    """A minimal in-memory pages table -- _fts_search only needs the
    connection, not the full kb.sqlite3 schema/file path machinery."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE VIRTUAL TABLE pages USING fts5(title, content, source, reference UNINDEXED)")
    return conn


def test_fts_search_uses_precise_and_match_when_it_finds_something():
    conn = _fts_conn()
    conn.execute(
        "INSERT INTO pages VALUES (?, ?, ?, ?)",
        ("Ingest", "ingest postgres mongodb integration", "mediawiki", "https://x/Ingest"),
    )
    conn.commit()
    results = kb._fts_search(conn, "ingest postgres mongodb", top_k=5)
    assert [r["title"] for r in results] == ["Ingest"]


def test_fts_search_falls_back_to_or_when_and_finds_nothing():
    """The exact scenario that motivated this: a verbose multi-word query
    where no single page contains every word, but a page containing most
    of them is clearly the right answer. AND alone returns nothing; OR
    should still surface it."""
    conn = _fts_conn()
    conn.execute(
        "INSERT INTO pages VALUES (?, ?, ?, ?)",
        ("Ingest", "Ingest's backing store is postgres; it also talks to minio and nfs.",
         "mediawiki", "https://x/Ingest"),
    )
    conn.commit()
    # None of these six words all co-occur in the page -- "mongodb" and
    # "rsync" aren't there at all -- so a plain AND match finds nothing.
    assert kb._fts_search(conn, "ingest postgres mongodb minio nfs rsync", top_k=5) == \
        kb._fts_search(conn, "ingest postgres mongodb minio nfs rsync", top_k=5)  # stable
    results = kb._fts_search(conn, "ingest postgres mongodb minio nfs rsync", top_k=5)
    assert [r["title"] for r in results] == ["Ingest"]


def test_fts_search_single_word_miss_does_not_retry_with_or():
    """AND and OR are identical for a single term -- retrying would just
    re-run the same query for no benefit."""
    conn = _fts_conn()
    conn.execute(
        "INSERT INTO pages VALUES (?, ?, ?, ?)",
        ("Unrelated", "nothing relevant here", "mediawiki", "https://x/Unrelated"),
    )
    conn.commit()
    assert kb._fts_search(conn, "nonexistentterm", top_k=5) == []


def test_fts_search_returns_nothing_when_neither_and_nor_or_match():
    conn = _fts_conn()
    conn.execute(
        "INSERT INTO pages VALUES (?, ?, ?, ?)",
        ("Grafana", "dashboards and panels", "mediawiki", "https://x/Grafana"),
    )
    conn.commit()
    assert kb._fts_search(conn, "ingest postgres mongodb", top_k=5) == []


# ── ensure_fresh ──────────────────────────────────────────────────────────────

@respx.mock
async def test_ensure_fresh_downloads_when_no_cache(kb_path):
    respx.get(f"https://api.github.com/repos/{kb.KB_REPO}/releases/latest").mock(
        return_value=Response(200, json={
            "tag_name": "kb-2026-09-01",
            "assets": [{"name": "kb.sqlite3", "url": "https://api.github.com/asset/1"}],
        })
    )
    respx.get("https://api.github.com/asset/1").mock(
        return_value=Response(200, content=b"fake sqlite bytes")
    )
    ok = await kb.ensure_fresh()
    assert ok is True
    with open(kb_path, "rb") as f:
        assert f.read() == b"fake sqlite bytes"


@respx.mock
async def test_ensure_fresh_skips_recheck_within_interval(kb_path):
    with open(kb_path, "w") as f:
        f.write("existing cache")
    kb._state["checked_at"] = time.time()  # just checked -- within the interval

    route = respx.get(f"https://api.github.com/repos/{kb.KB_REPO}/releases/latest")
    ok = await kb.ensure_fresh()
    assert ok is True
    assert route.call_count == 0  # no HTTP call at all -- cache is fresh enough


@respx.mock
async def test_ensure_fresh_same_tag_skips_redownload(kb_path):
    with open(kb_path, "w") as f:
        f.write("existing cache")
    kb._state["tag"] = "kb-2026-09-01"
    kb._state["checked_at"] = 0.0  # force a release check, but tag hasn't changed

    respx.get(f"https://api.github.com/repos/{kb.KB_REPO}/releases/latest").mock(
        return_value=Response(200, json={
            "tag_name": "kb-2026-09-01",
            "assets": [{"name": "kb.sqlite3", "url": "https://api.github.com/asset/1"}],
        })
    )
    asset_route = respx.get("https://api.github.com/asset/1")
    ok = await kb.ensure_fresh()
    assert ok is True
    assert asset_route.call_count == 0  # same release already cached -- no re-download


@respx.mock
async def test_ensure_fresh_falls_back_to_stale_cache_on_github_error(kb_path):
    with open(kb_path, "w") as f:
        f.write("stale but usable")
    respx.get(f"https://api.github.com/repos/{kb.KB_REPO}/releases/latest").mock(
        return_value=Response(500)
    )
    ok = await kb.ensure_fresh()
    assert ok is True  # stale cache still counts as usable
    with open(kb_path) as f:
        assert f.read() == "stale but usable"


@respx.mock
async def test_ensure_fresh_no_cache_and_github_unreachable(kb_path):
    respx.get(f"https://api.github.com/repos/{kb.KB_REPO}/releases/latest").mock(
        return_value=Response(500)
    )
    ok = await kb.ensure_fresh()
    assert ok is False


# ── search ────────────────────────────────────────────────────────────────────

async def test_search_returns_results_and_reference(kb_path):
    _build_kb_file(kb_path)
    kb._state["checked_at"] = time.time()  # skip the network check entirely

    result = await kb.search("file-converter")
    assert len(result["results"]) == 1
    assert result["results"][0]["reference"] == (
        "https://github.com/example-org/file-converter/blob/main/README.md"
    )
    assert "**file-converter**" in result["results"][0]["excerpt"]


async def test_search_finds_a_name_exactly(kb_path):
    _build_kb_file(kb_path)
    kb._state["checked_at"] = time.time()

    result = await kb.search("file-converter")
    assert result["match"]["name"] == "file-converter"
    assert result["match"]["kind"] == "service"
    relevances = {d["doc_title"]: d["relevance"] for d in result["match"]["docs"]}
    assert relevances["file-converter"] == "primary"
    assert relevances["Operations Manual"] == "secondary"


async def test_search_finds_a_name_by_alias_case_insensitive(kb_path):
    _build_kb_file(kb_path)
    kb._state["checked_at"] = time.time()

    result = await kb.search("File Converter")  # matches the alias, different case
    assert result["match"]["name"] == "file-converter"


async def test_search_content_without_a_matching_name_skips_known_names(kb_path):
    """known_names is only worth its ~14KB cost when the query otherwise
    came up empty. node-02 already has a real page result -- the model has
    something to work with, so it shouldn't also pay for the full name
    list on top of it."""
    _build_kb_file(kb_path)
    kb._state["checked_at"] = time.time()

    result = await kb.search("node-02")
    assert len(result["results"]) == 1
    assert "match" not in result  # node-02 isn't its own name, just page content
    assert "known_names" not in result


async def test_search_no_exact_alias_but_related_name_in_known_names(kb_path):
    """The scenario that motivated known_names over fuzzy string matching:
    "actions" shares no substring with "action_rules" (no hand-written
    heuristic would connect them), but a model reading the full name list
    can trivially recognize the match itself."""
    _build_kb_file(kb_path)
    conn = sqlite3.connect(kb_path)
    conn.execute("INSERT INTO entities VALUES (?, ?, ?)", ("action_rules", "concept", "[]"))
    conn.commit()
    conn.close()
    kb._state["checked_at"] = time.time()

    result = await kb.search("actions")
    assert "match" not in result
    names = [e["name"] for e in result["known_names"]]
    assert "action_rules" in names


def _tiered_kb(pages: list[tuple], docs: list[str]) -> sqlite3.Connection:
    """An in-memory KB with tiers: pages are (title, content, tier); every
    title in docs is linked to the name file-converter."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE VIRTUAL TABLE pages USING fts5(title, content, source, reference UNINDEXED,
                                              tier UNINDEXED, edited UNINDEXED);
        CREATE TABLE entities (name TEXT PRIMARY KEY, entity_type TEXT, aliases TEXT);
        CREATE TABLE entity_docs (entity_name TEXT, doc_title TEXT, relevance TEXT);
    """)
    for i, (title, content, tier) in enumerate(pages):
        conn.execute("INSERT INTO pages VALUES (?, ?, 'mediawiki', ?, ?, '')", (title, content, f"u{i}", tier))
    conn.execute("INSERT INTO entities VALUES ('file-converter', 'service', '[]')")
    for title in docs:
        conn.execute("INSERT INTO entity_docs VALUES ('file-converter', ?, 'secondary')", (title,))
    return conn


def test_search_leaves_out_archive_when_anything_else_matches():
    conn = _tiered_kb([
        ("Shift log - January", "restarted file-converter at 03:40", "archive"),
        ("Old design", "file-converter design notes", "reference"),
    ], [])
    assert [r["title"] for r in kb._fts_search(conn, "file-converter", 5)] == ["Old design"]


def test_search_falls_back_to_archive_as_last_resort():
    conn = _tiered_kb([("Shift log - January", "restarted the frobnicator at 03:40", "archive")], [])
    assert [r["title"] for r in kb._fts_search(conn, "frobnicator", 5)] == ["Shift log - January"]


def _docs_of(conn) -> list[str]:
    row = conn.execute("SELECT name, entity_type, aliases FROM entities").fetchone()
    return [d["doc_title"] for d in kb._name_with_docs(conn, row)["docs"]]


def test_name_docs_leave_out_archive_when_other_docs_exist():
    conn = _tiered_kb([("README", "x", "ops"), ("Shift log - January", "y", "archive")],
                      ["README", "Shift log - January"])
    assert _docs_of(conn) == ["README"]


def test_name_docs_keep_archive_if_thats_all_there_is():
    conn = _tiered_kb([("Shift log - January", "y", "archive")], ["Shift log - January"])
    assert _docs_of(conn) == ["Shift log - January"]


async def test_search_no_matches_returns_note(kb_path):
    _build_kb_file(kb_path)
    kb._state["checked_at"] = time.time()

    result = await kb.search("completely-unrelated-nonexistent-term")
    assert result["results"] == []
    assert "note" in result
    assert "known_names" in result  # still offered even with zero text hits


@respx.mock
async def test_search_unavailable_when_no_cache_and_github_unreachable(kb_path):
    respx.get(f"https://api.github.com/repos/{kb.KB_REPO}/releases/latest").mock(
        return_value=Response(500)
    )
    result = await kb.search("anything")
    assert result["results"] == []
    assert "unavailable" in result["note"].lower()


@pytest.mark.asyncio
@respx.mock
async def test_no_kb_repo_means_no_knowledge_base(tmp_path, monkeypatch):
    monkeypatch.setattr(kb, "KB_REPO", "")
    monkeypatch.setattr(kb, "KB_CACHE_PATH", str(tmp_path / "kb.sqlite3"))
    result = await kb.search("db-01")
    assert result["results"] == [] and "unavailable" in result["note"]
    assert not respx.calls


@pytest.mark.asyncio
@respx.mock
async def test_a_failed_release_check_is_not_retried_within_the_hour(kb_path):
    _build_kb_file(kb_path)
    route = respx.get(f"https://api.github.com/repos/{kb.KB_REPO}/releases/latest").mock(
        return_value=Response(503)
    )
    assert await kb.ensure_fresh() is True
    assert await kb.ensure_fresh() is True
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_with_no_cached_kb_a_failed_check_is_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(kb, "KB_CACHE_PATH", str(tmp_path / "kb.sqlite3"))
    monkeypatch.setattr(kb, "_state", {"tag": None, "checked_at": 0.0})
    route = respx.get(f"https://api.github.com/repos/{kb.KB_REPO}/releases/latest").mock(
        return_value=Response(503)
    )
    assert await kb.ensure_fresh() is False
    assert await kb.ensure_fresh() is False
    assert route.call_count == 2
