"""Tests for the Slack listener: lifecycle, and chunks → one Slack message
(no Slack connection)."""

from __future__ import annotations

import pytest

from sherlock.agent.loop import Chunk
from sherlock.slack import bot


class FakeClient:
    def __init__(self):
        self.updates = []

    async def chat_update(self, **kwargs):
        self.updates.append(kwargs)


async def _chunks(items):
    for item in items:
        yield item


def test_headings_and_rules_become_slack_mrkdwn():
    text = "## Top suspects\n\n**#1 — events-nfs**\n\n---\n\nSee [explorer](https://x.test/e)"

    assert bot._to_slack_mrkdwn(text) == "*Top suspects*\n\n*#1 — events-nfs*\n\n\nSee <https://x.test/e|explorer>"


@pytest.mark.asyncio
async def test_only_text_after_the_last_tool_call_is_posted():
    client = FakeClient()
    chunks = [
        {"type": "step", "text": "Let me map both symptoms first."},
        {"type": "evidence", "data": {"tool": "explore_systems"}},
        {"type": "step", "text": "Good — now the shared causes."},
        {"type": "evidence", "data": {"tool": "find_shared_causes"}},
        {"type": "step", "text": "Top suspect: "},
        {"type": "step", "text": "events-nfs."},
    ]

    await bot._stream_to_slack(client, "C1", "1.0", _chunks(chunks))

    update = client.updates[0]
    assert update["text"] == "Top suspect: events-nfs."
    assert update["blocks"][0]["elements"][0]["text"] == "🔍 Checked: System Explorer"



@pytest.mark.asyncio
async def test_slack_stays_off_without_tokens(monkeypatch):
    monkeypatch.setattr(bot, "SLACK_BOT_TOKEN", "")
    monkeypatch.setattr(bot, "SLACK_APP_TOKEN", "")
    await bot.start()
    assert bot.status() == "off"


@pytest.mark.asyncio
async def test_a_slack_connect_failure_is_reported_not_raised(monkeypatch):
    class BrokenHandler:
        def __init__(self, app, token):
            pass

        async def connect_async(self):
            raise RuntimeError("invalid_auth")

    monkeypatch.setattr(bot, "SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setattr(bot, "SLACK_APP_TOKEN", "xapp-test")
    monkeypatch.setattr(bot, "AsyncSocketModeHandler", BrokenHandler)
    await bot.start()
    await bot._state["task"]
    assert bot.status() == "failed: invalid_auth"
    await bot.stop()
    assert bot.status() == "off"


@pytest.mark.asyncio
async def test_slack_answers_in_process_with_the_thread_as_history(monkeypatch):
    seen = {}

    async def fake_chat(message, **kwargs):
        seen.update(kwargs, message=message)
        yield Chunk(type="step", text="Restart it from the runbook.")

    monkeypatch.setattr(bot.conversation, "chat", fake_chat)
    chunks = [c async for c in bot._call_chat("Ana: how do I restart X?", "slack:C1:1.0", "U1", "Ana", "#ops")]
    assert chunks == [{"type": "step", "text": "Restart it from the runbook.", "data": {}}]
    assert seen["interface"] == "slack" and seen["replace_history"] is True
    assert seen["session_id"] == "slack:C1:1.0" and seen["channel"] == "#ops"



@pytest.mark.asyncio
async def test_a_slack_connection_that_never_succeeds_does_not_block_start(monkeypatch):
    import asyncio

    class HangingHandler:
        def __init__(self, app, token):
            pass

        async def connect_async(self):
            await asyncio.sleep(3600)

        async def close_async(self):
            pass

    monkeypatch.setattr(bot, "SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setattr(bot, "SLACK_APP_TOKEN", "xapp-test")
    monkeypatch.setattr(bot, "AsyncSocketModeHandler", HangingHandler)
    await asyncio.wait_for(bot.start(), timeout=1)
    assert bot.status() == "connecting"
    await bot.stop()
    assert bot.status() == "off"
