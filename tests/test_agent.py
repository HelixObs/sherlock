"""Tests for sherlock.agent.loop's pure helpers (the streaming run() loop itself
needs a live Anthropic client and is exercised via live/manual testing)."""

from __future__ import annotations

import json

import pytest

from sherlock.agent.loop import (
    _cached_system,
    _cached_tools,
    _dedupe_known_names,
    _estimate_cost,
    _serialize_content_block,
    _served_content,
    _with_cache_breakpoint,
)


def test_first_known_names_miss_passes_through_unchanged():
    result = {"results": [], "known_names": [{"name": "action_rules", "kind": "concept"}], "note": "..."}
    out, shown = _dedupe_known_names(result, already_shown=False)
    assert out == result
    assert shown is True


def test_repeat_known_names_miss_is_truncated():
    """The scenario that motivated this: one question missed twice,
    resending the full ~285-name list both times -- ~14KB baked into
    history and re-billed on every turn after. The second miss should not
    repeat the list."""
    result = {"results": [], "known_names": [{"name": "action_rules", "kind": "concept"}] * 285, "note": "..."}
    out, shown = _dedupe_known_names(result, already_shown=True)
    assert "known_names" not in out
    assert "already given earlier" in out["note"]
    assert shown is True


def test_result_without_known_names_is_untouched():
    result = {"results": [{"title": "x"}], "match": {"name": "action_rules"}}
    out, shown = _dedupe_known_names(result, already_shown=False)
    assert out == result
    assert shown is False


# ── prompt caching ────────────────────────────────────────────────────────────

def test_estimate_cost_without_cache_matches_plain_input_output_pricing():
    cost = _estimate_cost("claude-sonnet-4-6", 1_000_000, 1_000_000)
    assert cost == 3.00 + 15.00


def test_estimate_cost_cache_write_costs_more_than_plain_input():
    """A cache write is a 1.25x premium on the base input rate -- more
    expensive than a normal input token, since it's a one-time cost that
    only pays off if the prefix actually gets reused later."""
    plain = _estimate_cost("claude-sonnet-4-6", 1_000_000, 0)
    with_write = _estimate_cost("claude-sonnet-4-6", 0, 0, cache_creation_tokens=1_000_000)
    assert with_write == pytest.approx(plain * 1.25)


def test_estimate_cost_cache_read_is_a_tenth_of_plain_input():
    plain = _estimate_cost("claude-sonnet-4-6", 1_000_000, 0)
    with_read = _estimate_cost("claude-sonnet-4-6", 0, 0, cache_read_tokens=1_000_000)
    assert with_read == pytest.approx(plain * 0.1)


def test_cached_system_wraps_text_with_ephemeral_breakpoint():
    result = _cached_system("You are Sherlock.")
    assert result == [{
        "type": "text",
        "text": "You are Sherlock.",
        "cache_control": {"type": "ephemeral"},
    }]


def test_cached_tools_marks_only_the_last_definition():
    """A cache breakpoint caches everything up to and including the marked
    block -- one breakpoint on the last tool is enough to cover the whole
    tools array, and marking every tool would waste the 4-breakpoint budget
    shared with the system prompt and history breakpoints."""
    tools = [{"name": "a"}, {"name": "b"}, {"name": "c"}]
    result = _cached_tools(tools)
    assert "cache_control" not in result[0]
    assert "cache_control" not in result[1]
    assert result[2] == {"name": "c", "cache_control": {"type": "ephemeral"}}
    # Original list must be untouched -- DEFINITIONS is a shared module-level
    # constant reused across every session.
    assert "cache_control" not in tools[2]


def test_cached_tools_handles_empty_list():
    assert _cached_tools([]) == []


def test_with_cache_breakpoint_tags_last_block_of_last_message():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "hello"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "hi"}, {"type": "tool_use", "id": "t1"}]},
    ]
    result = _with_cache_breakpoint(messages)
    assert result[0] == messages[0]  # untouched
    assert result[1]["content"][0] == {"type": "text", "text": "hi"}  # untouched
    assert result[1]["content"][1] == {"type": "tool_use", "id": "t1", "cache_control": {"type": "ephemeral"}}
    # Original messages list/dicts must be untouched -- these get persisted
    # to session.history as plain dicts; cache_control is an API-call-only
    # hint, not part of what was actually said.
    assert "cache_control" not in messages[1]["content"][1]


def test_with_cache_breakpoint_wraps_bare_string_content():
    """The very first seed message uses plain string content
    ({"role": "user", "content": "How do I restart L4? ..."}), not a list of
    blocks -- cache_control can only attach to a block, so this has to be
    promoted to a one-block list first."""
    messages = [{"role": "user", "content": "How do I restart L4?"}]
    result = _with_cache_breakpoint(messages)
    assert result[0]["content"] == [{
        "type": "text",
        "text": "How do I restart L4?",
        "cache_control": {"type": "ephemeral"},
    }]
    assert messages[0]["content"] == "How do I restart L4?"  # untouched


def test_with_cache_breakpoint_handles_empty_messages():
    assert _with_cache_breakpoint([]) == []


# ── Sonnet 5.5 content blocks ─────────────────────────────────────────────────

class _Block:
    def __init__(self, type, **fields):
        self.type = type
        self.__dict__.update(fields)


def test_thinking_block_is_echoed_with_its_signature():
    block = _Block("thinking", thinking="", signature="sig-abc")
    assert _serialize_content_block(block) == {"type": "thinking", "thinking": "", "signature": "sig-abc"}


def test_content_without_a_fallback_is_kept_whole():
    content = [_Block("thinking"), _Block("text"), _Block("tool_use")]
    assert _served_content(content) == content


def test_declined_models_thinking_and_tool_calls_are_dropped_after_a_fallback():
    text_before = _Block("text")
    after = [_Block("thinking"), _Block("tool_use")]
    content = [_Block("thinking"), text_before, _Block("tool_use"), _Block("fallback"), *after]
    assert _served_content(content) == [text_before, *after]


def test_sonnet_5_5_costs_two_thirds_of_sonnet_4_6_per_token():
    assert _estimate_cost("claude-sonnet-5-5", 1_000_000, 1_000_000) == pytest.approx(12.00)


# ── usage accounting ──────────────────────────────────────────────────────────

def test_usage_counters_get_each_questions_share(monkeypatch):
    from sherlock.agent import loop
    from sherlock.storage.sessions import Session

    calls = []
    monkeypatch.setattr(loop.mtx, "record_usage", lambda **kw: calls.append(kw))
    session = Session(id="s1")

    for _ in range(2):
        start = loop._usage(session)
        session.input_tokens += 1_000_000
        session.output_tokens += 100_000
        loop._record_usage(session, 0.0, start, ok=True)

    one_question = loop._estimate_cost(loop.MODEL, 1_000_000, 100_000)
    assert [c["cost_usd"] for c in calls] == pytest.approx([one_question, one_question])
    assert [c["tokens_input"] for c in calls] == [1_000_000, 1_000_000]


# ── tools and prompt ──────────────────────────────────────────────────────────

def test_no_tool_reads_logs_metrics_or_traces():
    from sherlock import tools
    names = {d["name"] for d in tools.DEFINITIONS}
    assert names == {
        "fetch_github_file", "search_kb", "read_doc",
        "explore_systems", "find_shared_causes", "ask_operator",
    }


def test_prompt_has_no_platform_terms():
    from sherlock.agent import prompt
    text = prompt.build().lower()
    text = " ".join(text.replace("`", " ").split())
    for word in ("entity", "entities", "helix", "herald", "instrument", "provenance", "hypothesis",
                 "observatory", "observer", "archiver", "telescope", "beamformer", "stage-3"):
        assert word not in text, word


# ── knowledge base reads and redaction ────────────────────────────────────────

def test_kb_redacts_credentials_in_commands_and_settings():
    from sherlock.sources import kb
    text = kb.redact(
        "ipmitool -I lanplus -U ADMIN -P hunter2 -H host power status\n"
        "password: hunter2\n"
        "api_key=abcd1234efgh5678\n"
        "https://user:hunter2@example.org/x"
    )
    assert "hunter2" not in text and "abcd1234efgh5678" not in text
    assert "ADMIN" not in text
    assert text.count("[REDACTED]") == 5


def test_kb_redaction_leaves_ordinary_text_alone():
    from sherlock.sources import kb
    text = "Reset your password from the account page. The -P flag sets the port."
    assert kb.redact(text) == text


def test_runbook_folder_link_reads_its_readme():
    from sherlock.tools.kb import _github_doc_url
    url = "https://github.com/example-org/runbooks/tree/main/runbooks/replicate"
    assert _github_doc_url(url) == (
        "https://raw.githubusercontent.com/example-org/runbooks/main/runbooks/replicate/README.md"
    )


GRAPH = {"nodes": [
    {"id": "acme-archiver", "name": "acme-archiver", "kind": "host"},
    {"id": "ingest-client", "name": "Ingest Client", "kind": "service"},
    {"id": "site-a", "name": "Site A", "kind": "site"},
    {"id": "loki", "name": "loki", "kind": "service"},
]}


def test_known_identifiers_are_hosts_and_services_from_the_graph():
    from sherlock.agent import guardrail
    known = guardrail.known_identifiers(GRAPH)
    assert known["acme-archiver"] == "HOSTNAME"
    assert known["ingest-client"] == "SERVICE_NAME"
    assert "site-a" not in known and "Site A" not in known
    assert guardrail.known_identifiers(None) == {}


def test_guardrail_redacts_known_names_only_inside_commands():
    from sherlock.agent import guardrail
    known = guardrail.known_identifiers(GRAPH)
    text, hit = guardrail.redact_known_identifiers(
        "On `acme-archiver`, run `ssh acme-archiver df -h` then check acme-archiver.", known,
    )
    assert hit
    assert text == "On `acme-archiver`, run `ssh HOSTNAME df -h` then check acme-archiver."


def test_guardrail_leaves_longer_names_alone():
    from sherlock.agent import guardrail
    known = guardrail.known_identifiers(GRAPH)
    text, hit = guardrail.redact_known_identifiers("`ssh acme-archiver2`", known)
    assert not hit and text == "`ssh acme-archiver2`"



@pytest.mark.asyncio
async def test_genericize_sends_only_commands_and_keeps_prose(monkeypatch):
    from sherlock.agent import guardrail
    import json as _json
    sent = {}

    class _Block:
        type = "text"
        def __init__(self, text): self.text = text

    class _Response:
        stop_reason = "end_turn"
        def __init__(self, text): self.content = [_Block(text)]

    class _Messages:
        async def create(self, **kw):
            sent["commands"] = _json.loads(kw["messages"][0]["content"])
            return _Response(_json.dumps(["`ssh HOSTNAME`", "`cctl power on HOSTNAME`"]))

    class _Client:
        messages = _Messages()

    monkeypatch.setattr(guardrail, "_client", lambda: _Client())
    text = "Log in to `mgmt-01` with `ssh mgmt-01`, then run `pwrctl on node-07` from `mgmt-01`."
    out = await guardrail.genericize(text)
    assert sent["commands"] == ["`ssh mgmt-01`", "`pwrctl on node-07`"]
    assert out == "Log in to `mgmt-01` with `ssh HOSTNAME`, then run `cctl power on HOSTNAME` from `mgmt-01`."


@pytest.mark.asyncio
async def test_genericize_keeps_the_original_when_the_reply_is_malformed(monkeypatch):
    from sherlock.agent import guardrail

    class _Messages:
        async def create(self, **kw):
            class R:
                stop_reason = "end_turn"
                content = [type("B", (), {"type": "text", "text": '["only one"]'})()]
            return R()

    monkeypatch.setattr(guardrail, "_client", lambda: type("C", (), {"messages": _Messages()})())
    text = "Run `ssh app-02` and `df -h /data`."
    assert await guardrail.genericize(text) == text


def test_site_notes_are_appended(tmp_path, monkeypatch):
    from sherlock.agent import prompt
    notes = tmp_path / "site.md"
    notes.write_text("Operators here are called wardens.\n")
    monkeypatch.setattr(prompt, "SITE_NOTES", str(notes))
    text = prompt.build()
    assert text.endswith("## About this site\n\nOperators here are called wardens.")


def test_missing_site_notes_file_is_skipped(monkeypatch):
    from sherlock.agent import prompt
    monkeypatch.setattr(prompt, "SITE_NOTES", "/nonexistent/site.md")
    assert "About this site" not in prompt.build()


# ── concurrent tool calls ─────────────────────────────────────────────────────

class _ToolUse:
    def __init__(self, name, **inp):
        self.id, self.name, self.input = f"tu-{name}", name, inp


@pytest.mark.asyncio
async def test_a_turns_tool_calls_run_concurrently_in_order(monkeypatch):
    import asyncio
    import time
    from sherlock.agent import loop

    async def slow_dispatch(name, args):
        await asyncio.sleep(0.2)
        return {"tool": name}

    monkeypatch.setattr(loop, "dispatch", slow_dispatch)
    calls = [_ToolUse("search_kb", query="a"), _ToolUse("explore_systems", node="b"), _ToolUse("read_doc", reference="c")]
    start = time.monotonic()
    results = await loop._run_tools(calls)
    assert time.monotonic() - start < 0.4
    assert [r["tool"] for r in results] == ["search_kb", "explore_systems", "read_doc"]


@pytest.mark.asyncio
async def test_one_failing_tool_does_not_fail_the_others(monkeypatch):
    from sherlock.agent import loop

    async def dispatch(name, args):
        if name == "read_doc":
            raise RuntimeError("boom")
        return {"ok": name}

    monkeypatch.setattr(loop, "dispatch", dispatch)
    results = await loop._run_tools([_ToolUse("search_kb"), _ToolUse("read_doc")])
    assert results == [{"ok": "search_kb"}, {"error": "boom"}]


@pytest.mark.asyncio
async def test_only_fetch_github_file_gets_the_operator_token(monkeypatch):
    from sherlock.agent import loop
    seen = {}

    async def dispatch(name, args):
        seen[name] = args
        return {}

    monkeypatch.setattr(loop, "dispatch", dispatch)
    await loop._run_tools([_ToolUse("fetch_github_file", url="u", center_line=1), _ToolUse("search_kb", query="q")], "ghp_x")
    assert seen["fetch_github_file"]["_token"] == "ghp_x"
    assert "_token" not in seen["search_kb"]


class _FakeStream:
    def __init__(self, final):
        self._final = final

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration

    async def get_final_message(self):
        return self._final


def _fake_client(*finals):
    from types import SimpleNamespace as NS
    queue = list(finals)
    messages = NS(stream=lambda **kw: _FakeStream(queue.pop(0)))
    return NS(beta=NS(messages=messages))


@pytest.mark.asyncio
async def test_asking_the_operator_alongside_a_tool_keeps_history_valid(monkeypatch):
    """ask_operator listed before another tool in the same turn: every
    tool_use still gets a tool_result, in order, so the reply can resume."""
    from types import SimpleNamespace as NS
    from sherlock.agent import loop
    from sherlock.storage.sessions import Session

    usage = NS(input_tokens=10, output_tokens=5, cache_creation_input_tokens=0, cache_read_input_tokens=0)
    final = NS(stop_reason="tool_use", usage=usage, content=[
        NS(type="tool_use", id="t1", name="ask_operator", input={"question": "Which site?", "context": "x"}),
        NS(type="tool_use", id="t2", name="search_kb", input={"query": "replicator"}),
    ])
    monkeypatch.setattr(loop, "_client", lambda: _fake_client(final))

    async def dispatch(name, args):
        return {"results": []}

    async def no_prefetch(*a, **k):
        return ""

    monkeypatch.setattr(loop, "dispatch", dispatch)
    monkeypatch.setattr(loop.prefetch, "context_for", no_prefetch)
    session = Session(id="s-ask")
    session.history = [{"role": "user", "content": "restart the replicator"}]

    chunks = [c async for c in loop.run(session, "restart the replicator")]

    assert [c.type for c in chunks][-1] == "question"
    results = session.history[-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["t1", "t2"]
    assert results[0]["content"] == loop.WAITING_FOR_OPERATOR
    assert json.loads(results[1]["content"]) == {"results": []}
