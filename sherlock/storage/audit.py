"""Sherlock audit log — write-only record of every exchange, in SQLite.

Every question/response pair is logged against the operator's identity,
whatever the interface or outcome. This table is never a retrieval source
for Sherlock itself — the agent loop must never query it. Operators paste
raw, unsanitized material into conversations, so a retrievable audit log
would be a live path for that material to leak back into future answers.

Distinct from sessions.py's sessions table: that one is read+write,
meant to be read back to resume context. This one is write-only by
contract, not just by convention.
"""

from __future__ import annotations

import json
import logging

from sherlock.storage import db

log = logging.getLogger(__name__)


async def write(
    *,
    session_id: str,
    interface: str,
    operator_id: str,
    operator_name: str,
    question: str,
    response: str,
    tools_used: list[str],
    model: str,
    cost_usd: float,
    latency_ms: int,
    filter_hit: bool = False,
    channel: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
    kb_version: str | None = None,
) -> None:
    """Append one exchange. Never raises — a logging failure must not fail
    the answer that produced it."""
    if not db.enabled():
        return
    row = (
        session_id, interface, operator_id or "unknown", operator_name,
        channel or None, kb_version, question, response,
        json.dumps(tools_used), model, cost_usd, latency_ms, int(filter_hit),
        input_tokens, output_tokens, cache_write_tokens, cache_read_tokens,
    )
    try:
        await db.run(_insert, row)
    except Exception:
        log.exception("audit.write failed")


def _insert(conn, row: tuple) -> None:
    conn.execute(
        """
        INSERT INTO audit
            (session_id, interface, operator_id, operator_name, channel,
             kb_version, question, response, tools_used, model,
             cost_usd, latency_ms, filter_hit,
             input_tokens, output_tokens, cache_write_tokens, cache_read_tokens)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        row,
    )
