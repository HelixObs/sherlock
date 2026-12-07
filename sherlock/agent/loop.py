"""Sherlock's agent loop.

Streams Chunk objects to the caller while Claude answers, calling tools as
it goes. The loop ends when Claude answers without a tool call, calls
ask_operator (waiting for operator input), or reaches the turn cap.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time as _time
from collections.abc import AsyncGenerator

import anthropic

from pydantic import BaseModel, Field

from sherlock import metrics as mtx
from sherlock.agent import guardrail, prefetch, prompt
from sherlock.sources import kb
from sherlock.storage import audit, sessions
from sherlock.storage.sessions import Session
from sherlock.tools import DEFINITIONS, dispatch

log = logging.getLogger(__name__)


class Chunk(BaseModel):
    """One NDJSON chunk streamed while Sherlock answers."""
    type: str           # "step" | "evidence" | "question" | "done" | "error"
    text: str = ""
    data: dict = Field(default_factory=dict)


MODEL      = os.environ.get("SHERLOCK_MODEL", "claude-sonnet-5-5")
# Thinking counts toward max_tokens, so this leaves room for it on top of
# the answer itself.
MAX_TOKENS = 16000
EFFORT     = os.environ.get("SHERLOCK_EFFORT", "medium")
# drop_block: a system prompt that changed between replies (a new deploy)
# invalidates earlier thinking blocks; drop them instead of failing the
# request. fallbacks: a declined request is re-run
# server-side on another model.
_BETAS = ["thinking-binding-controls-2026-08-01", "server-side-fallback-2026-07-01"]
_THINKING = {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
# Caps internal back-and-forth (model turn -> tool calls -> model turn...) for
# a single question, not a whole conversation — api/app.py resets
# session.turn_count to 0 at the start of every fresh question (chat or
# reply), so a long-running thread never inherits an earlier question's
# spent budget. This is a runaway-loop safety valve, not a cost control: a
# well-investigated single answer can legitimately spend several tool calls
# (a search_kb miss + re-query + a couple of follow-ups is normal), so this
# is set generous on purpose.
MAX_TURNS  = 25

# Pricing per million tokens (USD). Update if model changes.
_PRICING: dict[str, tuple[float, float]] = {
    # model-id: (input $/1M, output $/1M)
    "claude-sonnet-5-5":          (2.00, 10.00),
    "claude-sonnet-5":            (2.00, 10.00),
    "claude-sonnet-4-6":          (3.00, 15.00),
    "claude-opus-4-7":            (15.00, 75.00),
    "claude-haiku-4-5-20251001":  (0.80,  4.00),
}
_DEFAULT_PRICING = (3.00, 15.00)

_REFUSAL_MESSAGE = (
    "The model declined to answer this, and so did the fallback model. "
    "Try asking again with more context about what you are checking and why."
)


# Cache write/read multipliers on the base input rate (Anthropic's standard
# 5-minute ephemeral cache): a cache write costs 1.25x normal input price
# (one-time, the first time a prefix is cached), a cache read costs 0.1x
# (every subsequent turn that reuses it). Net win as soon as a cached
# prefix is reused even once within the TTL.
_CACHE_WRITE_MULTIPLIER = 1.25
_CACHE_READ_MULTIPLIER = 0.1


def _estimate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> float:
    input_rate, output_rate = _PRICING.get(model, _DEFAULT_PRICING)
    cost = input_tokens * input_rate + output_tokens * output_rate
    cost += cache_creation_tokens * input_rate * _CACHE_WRITE_MULTIPLIER
    cost += cache_read_tokens * input_rate * _CACHE_READ_MULTIPLIER
    return cost / 1_000_000


def _dedupe_known_names(result: dict, already_shown: bool) -> tuple[dict, bool]:
    """search_kb's known_names fallback is a full ~285-name dump -- fine
    once, but resending it on every repeat miss within one question baked
    the same ~14KB into history and re-billed it every turn after. The
    second and later miss within one run() call gets a short pointer
    instead; the caller resets already_shown per question.

    Returns (possibly-truncated result, updated already_shown).
    """
    if "known_names" not in result:
        return result, already_shown
    if not already_shown:
        return result, True
    truncated = {
        **{k: v for k, v in result.items() if k not in ("known_names", "note")},
        "note": (
            "No exact name/alias match for this query, same as a prior search "
            "for this question — the full known_names list was already given "
            "earlier in this conversation; re-read it there instead of "
            "requesting it again."
        ),
    }
    return truncated, already_shown


WAITING_FOR_OPERATOR = "[waiting for operator reply]"


def _args_summary(args: dict) -> str:
    return ", ".join(f"{k}={v!r}" for k, v in args.items())


async def _run_tool(tu, github_token: str) -> dict:
    args = dict(tu.input)
    if tu.name == "fetch_github_file" and github_token:
        args["_token"] = github_token
    start = _time.monotonic()
    try:
        result = await dispatch(tu.name, args)
        mtx.tool_calls_total.labels(tool_name=tu.name, status="success").inc()
    except Exception as exc:
        result = {"error": str(exc)}
        mtx.tool_calls_total.labels(tool_name=tu.name, status="failed").inc()
    finally:
        mtx.tool_call_duration_seconds.labels(tool_name=tu.name).observe(_time.monotonic() - start)
    return result


async def _run_tools(calls: list, github_token: str = "") -> list[dict]:
    """Run one turn's tool calls concurrently; results in call order."""
    return list(await asyncio.gather(*(_run_tool(tu, github_token) for tu in calls)))


def _client() -> anthropic.AsyncAnthropic:
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    return anthropic.AsyncAnthropic(api_key=api_key)


# ---------------------------------------------------------------------------
# Prompt caching
# ---------------------------------------------------------------------------
# Without this, every turn -- including the final one that just writes prose
# with no tool call -- resends the full system prompt, tool definitions, and
# entire session.history as fresh, full-price input tokens. Measured on a
# real investigation: the no-op final-answer turn alone cost nearly as much
# as all four preceding search_kb turns combined, purely from re-sending
# context that hadn't changed. cache_control breakpoints mark a prefix as
# reusable: a cache write costs 1.25x normal input price once, a cache read
# costs 0.1x on every later turn that reuses it (see _estimate_cost).
#
# Three breakpoints (Anthropic allows up to 4 per request):
#   1. End of the system prompt -- identical for every turn and every
#      conversation until the next deploy.
#   2. End of the tool definitions -- static, essentially never changes.
#   3. End of session.history as of the previous turn -- moves forward each
#      turn, so only the newest tool_result/reply pays full price; the
#      Anthropic SDK/cache doesn't care that the breakpoint moves, since
#      each turn's request is still byte-identical up to its own breakpoint.
# A prefix under ~1024 tokens (Sonnet's minimum) is silently not cached --
# no error, just no benefit, so this is always safe to include even on a
# short first turn.

def _cached_system(system_text: str) -> list[dict]:
    return [{"type": "text", "text": system_text, "cache_control": {"type": "ephemeral"}}]


def _cached_tools(definitions: list[dict]) -> list[dict]:
    if not definitions:
        return definitions
    return [
        {**d, "cache_control": {"type": "ephemeral"}} if i == len(definitions) - 1 else d
        for i, d in enumerate(definitions)
    ]


def _with_cache_breakpoint(messages: list[dict]) -> list[dict]:
    """Return messages with a cache breakpoint on the last block of the last
    message -- a copy, so the cache_control marker never leaks into
    session.history itself (which gets persisted and resent as plain dicts;
    it should stay exactly what was actually said, not carry API-only
    hints from whichever turn happened to be last when it was added)."""
    if not messages:
        return messages
    last = messages[-1]
    content = last["content"]
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
    if not blocks:
        return messages
    blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
    return [*messages[:-1], {**last, "content": blocks}]


def _serialize_content_block(block) -> dict:
    """Minimal, explicit reconstruction of an assistant content block for
    session.history — deliberately not block.model_dump(), which includes
    response-only fields the API rejects if they're sent back in a later
    request. Only the block types Sherlock's loop actually produces
    are whitelisted; anything else falls back to model_dump() as a
    best-effort rather than dropping the block entirely. Thinking blocks
    go back exactly as received -- their signature is checked."""
    if block.type == "text":
        return {"type": "text", "text": block.text}
    if block.type == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    if block.type == "thinking":
        return {"type": "thinking", "thinking": block.thinking, "signature": block.signature}
    if block.type == "redacted_thinking":
        return {"type": "redacted_thinking", "data": block.data}
    return block.model_dump()


def _served_content(content: list) -> list:
    """The blocks of a turn that count after a server-side fallback. Before
    the last fallback block, only text survives: the declined model's
    thinking and tool calls must not be echoed back or run."""
    last = max((i for i, b in enumerate(content) if b.type == "fallback"), default=None)
    if last is None:
        return list(content)
    return [b for b in content[:last] if b.type == "text"] + list(content[last + 1:])


async def run(
    session: Session,
    question: str = "",
    operator_id: str = "",
    operator_name: str = "",
    channel: str = "",
) -> AsyncGenerator[Chunk, None]:
    """Answer the latest message in session.history.

    question/operator_id/operator_name describe *this specific call*, not
    the session as a whole — a thread can have several operators, so
    identity is logged per exchange to the audit table, not stored on the
    session. question is whatever the caller actually sent this turn (a
    chat message, a reply, or a full re-fetched Slack transcript) — used
    only for the audit record, not reasoning.

    Yields Chunk objects:
      type="step"         — narration or a tool call announcement
      type="evidence"     — raw tool result
      type="question"     — operator question (data from ask_operator)
      type="error"        — unrecoverable error
      type="done"         — answer complete
    """
    cached_system = _cached_system(prompt.build())
    cached_tools = _cached_tools(DEFINITIONS)

    if session.history and session.history[-1]["role"] == "user" \
            and isinstance(session.history[-1]["content"], str):
        asked = session.history[-1]["content"]
        found = await prefetch.context_for(prefetch.latest_message(asked, operator_name))
        if found:
            session.history[-1]["content"] = [
                {"type": "text", "text": asked}, {"type": "text", "text": found},
            ]

    try:
        client = _client()
    except RuntimeError as exc:
        yield Chunk(type="error", text=str(exc))
        yield _done_chunk(session)
        await audit.write(
            session_id=session.id, interface=session.interface,
            operator_id=operator_id, operator_name=operator_name, channel=channel,
            question=question, response=f"error: {exc}", tools_used=[],
            model=MODEL, cost_usd=0.0, latency_ms=0,
        )
        return

    started = _time.monotonic()
    usage_at_start = _usage(session)
    tools_used: list[str] = []
    # Scoped to this run() call, not the Session, so a new question later
    # still gets the full list fresh. See _dedupe_known_names.
    kb_known_names_shown = False
    refused = False

    while session.turn_count < MAX_TURNS:
        session.turn_count += 1
        full_text = ""
        tool_uses = []

        # ── Stream one turn ───────────────────────────────────────────────────
        # Text is buffered, not yielded live token-by-token: whichever turn
        # ends the loop (no further tool calls) IS the final answer, and it
        # has to pass through guardrail.sanitize() before anything reaches
        # the operator or the audit log — sanitization needs the complete
        # text, so nothing can be released mid-stream. We only find out
        # after a turn completes whether it was the final one, so this
        # applies uniformly rather than only to a turn we could've
        # predicted in advance.
        turn_start = _time.monotonic()
        first_token_at = None
        async with client.beta.messages.stream(
            model=MODEL,
            system=cached_system,
            messages=_with_cache_breakpoint(session.history),
            tools=cached_tools,
            max_tokens=MAX_TOKENS,
            thinking=_THINKING,
            output_config={"effort": EFFORT},
            betas=_BETAS,
            extra_body={"fallbacks": "default"},
        ) as stream:
            async for event in stream:
                # content_block_start fires for the first block of any kind
                # — text or tool_use — so a turn that goes straight to a
                # tool call with no narration still gets a TTFB sample.
                # content_block_delta alone would miss that case, since it
                # only checked for a .text attribute.
                if first_token_at is None and event.type == "content_block_start":
                    first_token_at = _time.monotonic()
                if (
                    event.type == "content_block_delta"
                    and hasattr(event.delta, "text")
                ):
                    full_text += event.delta.text

            final = await stream.get_final_message()

        if first_token_at is not None:
            mtx.ttfb_seconds.labels(model=MODEL).observe(first_token_at - turn_start)

        # Accumulate token usage for cost estimate. Also kept per-turn (not
        # just accumulated) so each tool call this turn triggered can be
        # attributed to the API call that requested it -- see the evidence
        # chunk below. Note this is the whole turn's usage, not a marginal
        # cost for an individual tool: input_tokens already reflects the
        # full resent history at this point, so with N tool-calling turns
        # in one answer, each one resends everything before it.
        turn_input_tokens = final.usage.input_tokens if final.usage else 0
        turn_output_tokens = final.usage.output_tokens if final.usage else 0
        if final.usage:
            session.input_tokens  += final.usage.input_tokens
            session.output_tokens += final.usage.output_tokens
            # Reported separately from input_tokens by the API -- a cache
            # write/read is never double-counted in input_tokens itself.
            session.cache_creation_tokens += final.usage.cache_creation_input_tokens or 0
            session.cache_read_tokens     += final.usage.cache_read_input_tokens or 0

        # A decline that survived the fallback: its partial output is
        # discarded, not kept in history or shown.
        if final.stop_reason == "refusal":
            refused = True
            full_text = ""
            break

        served = _served_content(final.content)
        full_text = "".join(b.text for b in served if b.type == "text")

        # Collect tool_use blocks from the final message.
        for block in served:
            if block.type == "tool_use":
                tool_uses.append(block)

        # Record assistant turn (full content, including tool_use blocks).
        # final.content holds typed Anthropic SDK objects (TextBlock,
        # ToolUseBlock, ...) — every other entry in session.history is
        # already a plain dict (tool results, seed messages), and dicts
        # are what sessions.save() needs to persist history at all.
        #
        # block.model_dump() looked like the obvious conversion, but it
        # dumps every field the SDK's *response* model defines — including
        # response-only fields (e.g. parsed_output) that the API's request
        # schema rejects outright when they're echoed back in a later
        # message's history ("Extra inputs are not permitted"). Rebuilding
        # each block explicitly, with only the fields a request actually
        # accepts, avoids depending on exactly which extra fields today's
        # SDK version happens to attach to a response block.
        session.history.append({
            "role": "assistant",
            "content": [_serialize_content_block(block) for block in served],
        })

        # ── No tool calls → this turn is the answer ──
        if not tool_uses:
            break

        # This turn continues (more tool calls coming) — full_text here is
        # scene-setting narration ("Let me check X first…"), not a final
        # answer, so it's released as-is rather than sanitized: sanitizing
        # every turn would add a guardrail LLM call per tool-calling round,
        # for text that isn't the thing this guardrail exists to catch.
        if full_text:
            yield Chunk(type="step", text=full_text)

        # ── Dispatch tool calls ───────────────────────────────────────────────
        # Real tools run concurrently; ask_operator is a loop-control tool
        # with no handler. Every tool_use gets a tool_result, in order, or
        # the next request is rejected — ask_operator's is a placeholder the
        # operator's reply replaces (see api.app._patch_waiting_placeholder).
        calls = [tu for tu in tool_uses if tu.name != "ask_operator"]
        asked = next((tu for tu in tool_uses if tu.name == "ask_operator"), None)

        for tu in calls:
            yield Chunk(type="step", text=f"\n→ **{tu.name}**({_args_summary(tu.input)})\n")

        results = await _run_tools(calls, session.github_token)

        contents: dict[str, str] = {}
        for tu, result in zip(calls, results):
            if tu.name == "search_kb" and isinstance(result, dict):
                result, kb_known_names_shown = _dedupe_known_names(result, kb_known_names_shown)
            tools_used.append(tu.name)
            contents[tu.id] = json.dumps(result)
            log.info(
                "tool %s(%s) → %d chars (turn used %d in / %d out tokens)",
                tu.name, _args_summary(tu.input), len(contents[tu.id]), turn_input_tokens, turn_output_tokens,
            )
            yield Chunk(
                type="evidence",
                data={
                    "tool": tu.name,
                    "args": tu.input,
                    "result": result,
                    # The whole turn's usage, shared by every tool this turn
                    # requested — not a marginal cost per tool.
                    "turn_tokens_input": turn_input_tokens,
                    "turn_tokens_output": turn_output_tokens,
                },
            )

        session.history.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tu.id,
             "content": contents.get(tu.id, WAITING_FOR_OPERATOR)}
            for tu in tool_uses
        ]})

        if asked is not None:
            yield Chunk(type="question", text=asked.input.get("question", ""), data=asked.input)
            _record_usage(session, started, usage_at_start, ok=True)
            # Durable now — a reply hours or days later resumes this exact state.
            await sessions.save(session)
            # Not sanitized: Sherlock asking the operator something is not a
            # directive, and out of the guardrail's scope.
            await _persist_audit(
                session, question, asked.input.get("question", ""), tools_used,
                operator_id, operator_name, started, usage_at_start, False, channel,
            )
            return

    # Reached turn cap, or the model finished speaking naturally with no
    # further tool calls — either way, full_text from the last turn is the
    # actual answer. It was buffered, not streamed live (see the comment
    # above the streaming block), so this is the first point it can be
    # released — after sanitization, not before.
    sanitized_text, filter_hit = await guardrail.sanitize(full_text.strip())

    if session.turn_count >= MAX_TURNS:
        yield Chunk(
            type="step",
            text="\n\n*Turn limit reached. Summarising based on evidence gathered so far.*\n",
        )
    if sanitized_text:
        yield Chunk(type="step", text=sanitized_text)
    if refused:
        sanitized_text = _REFUSAL_MESSAGE
        yield Chunk(type="error", text=_REFUSAL_MESSAGE)

    _record_usage(session, started, usage_at_start, ok=not refused)
    await sessions.save(session)
    await _persist_audit(
        session, question, sanitized_text, tools_used,
        operator_id, operator_name, started, usage_at_start, filter_hit, channel,
    )
    yield _done_chunk(session)


async def _persist_audit(
    session: Session,
    question: str,
    response_text: str,
    tools_used: list[str],
    operator_id: str,
    operator_name: str,
    start: float,
    usage_at_start: tuple[int, int, int, int],
    filter_hit: bool = False,
    channel: str = "",
) -> None:
    """One row per question: tokens and cost are this question's share,
    not the conversation's running total."""
    spent = [now - before for now, before in zip(_usage(session), usage_at_start)]
    duration_ms = int((_time.monotonic() - start) * 1000)
    await audit.write(
        session_id=session.id,
        interface=session.interface,
        operator_id=operator_id,
        operator_name=operator_name,
        channel=channel,
        question=question,
        response=response_text,
        tools_used=tools_used,
        model=MODEL,
        cost_usd=_estimate_cost(MODEL, *spent),
        latency_ms=duration_ms,
        filter_hit=filter_hit,
        input_tokens=spent[0],
        output_tokens=spent[1],
        cache_write_tokens=spent[2],
        cache_read_tokens=spent[3],
        kb_version=kb.version(),
    )


def _usage(session: Session) -> tuple[int, int, int, int]:
    return (
        session.input_tokens, session.output_tokens,
        session.cache_creation_tokens, session.cache_read_tokens,
    )


def _record_usage(
    session: Session,
    start: float,
    usage_at_start: tuple[int, int, int, int],
    ok: bool,
) -> None:
    spent = [now - before for now, before in zip(_usage(session), usage_at_start)]
    mtx.record_usage(
        model=MODEL,
        duration_ms=int((_time.monotonic() - start) * 1000),
        ok=ok,
        tokens_input=spent[0],
        tokens_output=spent[1],
        cost_usd=_estimate_cost(MODEL, *spent),
    )


def _done_chunk(session: Session) -> Chunk:
    cost = _estimate_cost(
        MODEL, session.input_tokens, session.output_tokens,
        session.cache_creation_tokens, session.cache_read_tokens,
    )
    return Chunk(
        type="done",
        text="",
        data={
            "input_tokens":         session.input_tokens,
            "output_tokens":        session.output_tokens,
            "cache_creation_tokens": session.cache_creation_tokens,
            "cache_read_tokens":     session.cache_read_tokens,
            "cost_usd":             round(cost, 6),
            "model":                MODEL,
        },
    )
