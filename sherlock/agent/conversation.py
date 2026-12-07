"""One conversation turn, shared by the HTTP API and the Slack listener.

chat() and reply() load or create the session, serialize turns on the same
session, put the new message into its history, run the agent loop and
stream its chunks back. The caller only decides where the chunks go: an
NDJSON response, or a single Slack message.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator

from sherlock import metrics as mtx
from sherlock.agent import loop
from sherlock.agent.loop import Chunk
from sherlock.storage import audit, sessions

log = logging.getLogger(__name__)


async def chat(
    message: str,
    *,
    session_id: str = "",
    interface: str = "web",
    replace_history: bool = False,
    github_token: str = "",
    operator_id: str = "",
    operator_name: str = "",
    channel: str = "",
) -> AsyncGenerator[Chunk, None]:
    """Start or continue a conversation with a new message.

    session_id gives a deterministic, resumable key (a Slack thread's
    slack:{channel}:{thread_ts}); empty mints a UUID. The first chunk
    carries data.session_id.

    replace_history=True (Slack): message is the complete thread transcript,
    fetched fresh from Slack, and replaces the session's history; appending
    it would resend the same conversation. False (web): the message is
    appended, or answers a pending ask_operator question.
    """
    session = await sessions.get_or_create(
        session_id=session_id, interface=interface, github_token=github_token,
    )
    async with sessions.lock_for(session.id):
        if replace_history:
            # A replaced transcript is never a resume of a pending
            # ask_operator question, so it gets a fresh turn budget. Token
            # totals stay cumulative: that's cost, not loop control.
            session.history = [{"role": "user", "content": message}]
            session.turn_count = 0
        elif not session.history:
            session.history.append({"role": "user", "content": message})
        elif not patch_waiting_placeholder(session, message):
            session.turn_count = 0
        await sessions.touch(session.id)

        yield Chunk(type="step", text="...", data={"session_id": session.id})
        async for chunk in _run(session, message, operator_id, operator_name, channel, "chat"):
            yield chunk


async def reply(
    session: sessions.Session,
    content: str,
    *,
    operator_id: str = "",
    operator_name: str = "",
    channel: str = "",
) -> AsyncGenerator[Chunk, None]:
    """Continue an existing session with an operator reply, usually the
    answer to an ask_operator question."""
    async with sessions.lock_for(session.id):
        if not patch_waiting_placeholder(session, content):
            # Nothing was waiting, so this is a fresh question.
            session.turn_count = 0
        await sessions.touch(session.id)
        async for chunk in _run(session, content, operator_id, operator_name, channel, "reply"):
            yield chunk


async def _run(
    session: sessions.Session, question: str,
    operator_id: str, operator_name: str, channel: str, query_type: str,
) -> AsyncGenerator[Chunk, None]:
    mtx.inflight_requests.labels(query_type=query_type).inc()
    try:
        async for chunk in loop.run(session, question, operator_id, operator_name, channel):
            yield chunk
    except Exception as exc:
        log.exception("agent error")
        yield Chunk(type="error", text=str(exc))
        yield Chunk(type="done", text="")
        await audit.write(
            session_id=session.id, interface=session.interface,
            operator_id=operator_id, operator_name=operator_name, channel=channel,
            question=question, response=f"error: {exc}", tools_used=[],
            model="", cost_usd=0.0, latency_ms=0,
        )
    finally:
        mtx.inflight_requests.labels(query_type=query_type).dec()


def patch_waiting_placeholder(session: sessions.Session, operator_reply: str) -> bool:
    """Put the operator's reply where a pending ask_operator question left
    its placeholder.

    Returns True if a placeholder was found and replaced: the reply resumes
    the paused question, within the same turn budget. Returns False if
    nothing was waiting: the reply is appended as a new message, a new
    question, so the caller resets the turn budget (see MAX_TURNS in
    agent/loop.py).
    """
    for msg in reversed(session.history):
        if msg["role"] != "user":
            continue
        content = msg.get("content", [])
        if not isinstance(content, list):
            continue
        for item in content:
            if (
                isinstance(item, dict)
                and item.get("type") == "tool_result"
                and item.get("content") == loop.WAITING_FOR_OPERATOR
            ):
                item["content"] = operator_reply
                return True
    session.history.append({"role": "user", "content": operator_reply})
    return False
