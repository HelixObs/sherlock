"""Session store with a durable SQLite backing store.

The in-memory dict is a hot cache, not the source of truth: sessions are
write-through persisted to the `sessions` table (see
migrations/001_init.sql), and a cache miss — whether from idle eviction or
a process restart — falls back to a DB read before giving up. This means the
idle TTL only tunes memory usage; it no longer determines whether a
conversation is recoverable.

Session ids are either a server-minted UUID (web) or a client-supplied,
deterministic key derived from a Slack thread (slack:{channel_id}:{thread_ts}),
so a reply landing in an old thread resumes the exact prior conversation
regardless of how much time has passed.

`github_token` is deliberately excluded from persistence — it lives only in
the in-memory Session and is lost on cache eviction; the operator resupplies
it if needed, since it isn't part of the conversational state.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field

from sherlock.storage import db

log = logging.getLogger(__name__)

_HOT_TTL = 30 * 60  # seconds — RAM-tuning only; DB is the durable copy


@dataclass
class Session:
    id: str
    interface: str = "web"   # "web" | "slack"
    history: list[dict] = field(default_factory=list)
    turn_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    # Prompt-cache accounting (see agent/loop.py's cache_control breakpoints) --
    # in-memory only like github_token below, not persisted: these only
    # affect cost math within a single run() call, and unlike
    # input_tokens/output_tokens there's no audit/billing requirement to
    # survive a mid-answer restart, which would be the only case
    # that loses anything by not persisting them.
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    github_token: str = ""   # operator-supplied PAT; lives only in memory, never persisted
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


_store: dict[str, Session] = {}
_locks: dict[str, asyncio.Lock] = {}


def lock_for(session_id: str) -> asyncio.Lock:
    """Per-session lock serializing concurrent turns against the same id.

    Two operators messaging the same Slack thread within the same few
    seconds both resolve to the same session_id, and without this they'd
    share the same in-memory Session object with no isolation: session
    mutation spans multiple `await` points (the Anthropic call chief among
    them), so one request's history replacement/append can be silently
    clobbered mid-flight by the other. Callers hold this for the full turn
    — from before session.history is first touched through the final
    sessions.save() — not just around a single store operation. Different
    session_ids never contend; this only serializes a session against
    itself.
    """
    lock = _locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[session_id] = lock
    return lock


async def get_or_create(
    session_id: str = "",
    interface: str = "web",
    github_token: str = "",
) -> Session:
    """Resume session_id if it exists (memory, then DB); otherwise create it.

    Pass an explicit session_id for a deterministic key (Slack threads);
    leave it empty for a server-minted UUID (web default). Safe to call
    against a session_id that already has durable state — e.g. after a bot
    restart re-derives the same slack:{channel}:{thread_ts} key — since the
    DB is checked before anything is created fresh.
    """
    if session_id:
        existing = await get(session_id)
        if existing is not None:
            return existing
    else:
        session_id = str(uuid.uuid4())

    s = Session(
        id=session_id, interface=interface, github_token=github_token,
    )
    _store[s.id] = s
    await save(s)
    return s


async def get(session_id: str) -> Session | None:
    """Return the Session for session_id, checking the hot cache then the DB."""
    s = _store.get(session_id)
    if s is not None:
        if time.time() - s.updated_at > _HOT_TTL:
            del _store[session_id]  # evict; still recoverable from DB below
        else:
            return s

    s = await _load(session_id)
    if s is not None:
        _store[s.id] = s
    return s


async def touch(session_id: str) -> None:
    """Cheap in-memory access-time bump; call save() to persist real changes."""
    if session_id in _store:
        _store[session_id].updated_at = time.time()


async def save(s: Session) -> None:
    """Write-through persist the full session state to the sessions table.

    Never raises — a persistence hiccup degrades to "this turn isn't
    durable yet," not a failed answer. The in-memory copy (the one
    the agent loop is actually using) is unaffected either way.
    """
    s.updated_at = time.time()
    if not db.enabled():
        return
    try:
        await db.run(_upsert, s)
    except Exception:
        log.exception("sessions.save failed for %s", s.id)


def _upsert(conn, s: Session) -> None:
    conn.execute(
        """
        INSERT INTO sessions
            (id, interface, history, turn_count, input_tokens, output_tokens, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        ON CONFLICT (id) DO UPDATE SET
            history       = excluded.history,
            turn_count    = excluded.turn_count,
            input_tokens  = excluded.input_tokens,
            output_tokens = excluded.output_tokens,
            updated_at    = excluded.updated_at
        """,
        (
            s.id, s.interface,
            # default=str is a backstop: history should already be plain
            # dicts (agent/loop.py converts SDK objects before appending).
            json.dumps(s.history, default=str),
            s.turn_count, s.input_tokens, s.output_tokens,
        ),
    )


async def _load(session_id: str) -> Session | None:
    if not db.enabled():
        return None
    try:
        row = await db.run(
            lambda conn: conn.execute(
                "SELECT id, interface, history, turn_count, input_tokens, output_tokens "
                "FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        )
    except Exception:
        log.exception("sessions.load failed for %s", session_id)
        return None
    if row is None:
        return None
    return Session(
        id=row["id"],
        interface=row["interface"],
        history=json.loads(row["history"]),
        turn_count=row["turn_count"],
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
    )


def expire_old() -> None:
    """Prune the in-memory cache. Harmless — evicted sessions stay in the DB."""
    now = time.time()
    dead = [sid for sid, s in _store.items() if now - s.updated_at > _HOT_TTL]
    for sid in dead:
        del _store[sid]
