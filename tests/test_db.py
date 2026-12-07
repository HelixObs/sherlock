"""Tests for the SQLite store: migrations, sessions and the audit log."""

from __future__ import annotations

import json
import sqlite3

import pytest

from sherlock.storage import audit, db, sessions


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA_DIR", str(tmp_path))
    db.migrate()
    return tmp_path


def _rows(table: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db.path())
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(f"SELECT * FROM {table}").fetchall()
    finally:
        conn.close()


def test_migrate_is_idempotent(data_dir):
    db.migrate()
    assert [r["name"] for r in _rows("schema_migrations")] == ["001_init.sql"]


async def test_session_survives_a_cold_cache(data_dir):
    s = await sessions.get_or_create(session_id="slack:C1:123.4", interface="slack")
    s.history = [{"role": "user", "content": "is L4 up?"}]
    s.turn_count = 3
    s.input_tokens = 100
    await sessions.save(s)

    sessions._store.clear()
    loaded = await sessions.get("slack:C1:123.4")
    assert loaded is not None
    assert loaded.history == [{"role": "user", "content": "is L4 up?"}]
    assert (loaded.turn_count, loaded.input_tokens, loaded.interface) == (3, 100, "slack")


async def test_saving_twice_updates_one_row(data_dir):
    s = await sessions.get_or_create(session_id="web-1", interface="web")
    s.history = [{"role": "user", "content": "one"}]
    await sessions.save(s)
    s.history.append({"role": "assistant", "content": "two"})
    await sessions.save(s)
    rows = _rows("sessions")
    assert len(rows) == 1
    assert len(json.loads(rows[0]["history"])) == 2


async def test_github_token_is_never_persisted(data_dir):
    s = await sessions.get_or_create(session_id="web-2", github_token="ghp_secret")
    await sessions.save(s)
    assert "ghp_secret" not in json.dumps([dict(r) for r in _rows("sessions")])


async def test_audit_row_records_the_exchange(data_dir):
    await audit.write(
        session_id="slack:C1:123.4", interface="slack",
        operator_id="U1", operator_name="Ana", channel="#ops",
        question="is the scheduler up?", response="Check app-02.", tools_used=["search_kb"],
        model="claude-sonnet-5-5", cost_usd=0.01, latency_ms=900, filter_hit=True,
        kb_version="kb-2026-12-04",
    )
    (row,) = _rows("audit")
    assert row["operator_name"] == "Ana" and row["channel"] == "#ops"
    assert row["kb_version"] == "kb-2026-12-04"
    assert json.loads(row["tools_used"]) == ["search_kb"]
    assert row["filter_hit"] == 1
    assert row["ts"].endswith("Z")


async def test_nothing_is_written_without_a_data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA_DIR", "")
    s = await sessions.get_or_create(session_id="web-3")
    await sessions.save(s)
    await audit.write(
        session_id="web-3", interface="web", operator_id="", operator_name="",
        question="q", response="r", tools_used=[], model="", cost_usd=0, latency_ms=0,
    )
    assert list(tmp_path.iterdir()) == []


async def test_audit_cost_is_each_questions_share(data_dir):
    from sherlock.agent import loop
    from sherlock.storage.sessions import Session

    session = Session(id="slack:C1:9.9", interface="slack")
    for _ in range(2):
        start = loop._usage(session)
        session.input_tokens += 1_000_000
        session.output_tokens += 100_000
        session.cache_read_tokens += 500_000
        await loop._persist_audit(session, "q", "a", [], "U1", "Ana", 0.0, start)

    one = loop._estimate_cost(loop.MODEL, 1_000_000, 100_000, 0, 500_000)
    rows = _rows("audit")
    assert [r["cost_usd"] for r in rows] == pytest.approx([one, one])
    assert [(r["input_tokens"], r["output_tokens"], r["cache_read_tokens"]) for r in rows] == [
        (1_000_000, 100_000, 500_000)] * 2
