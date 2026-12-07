"""Sherlock — the one process: HTTP API, plus the Slack listener when its
tokens are set."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from sherlock import metrics as mtx
from sherlock.agent import conversation
from sherlock.agent.loop import Chunk
from sherlock.api.models import ChatRequest, ReplyRequest
from sherlock.slack import bot
from sherlock.sources import github_tokens, graphs
from sherlock.storage import db, sessions

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await bot.start()
    refresher = asyncio.create_task(_refresh_graphs())
    try:
        yield
    finally:
        refresher.cancel()
        await bot.stop()


async def _refresh_graphs() -> None:
    """Keep the system graph, and the team graphs merged into it, fresh even when
    nobody is asking, so /health and the metrics say how they stand."""
    while True:
        try:
            await graphs.graph("explorer")
        except Exception:
            log.exception("explorer: background refresh failed")
        await asyncio.sleep(graphs.EXPLORER_REFRESH_INTERVAL_SECONDS)


app = FastAPI(title="Sherlock", description="AI troubleshooting assistant", lifespan=lifespan)
# Off by default — never set this in production. Exists so dev/chat.html
# (a local, no-build chat UI opened straight from disk as a file:// page) can
# call a locally-running server from the browser. Enable with
# SHERLOCK_DEV_CORS=1 only on your own machine.
if os.environ.get("SHERLOCK_DEV_CORS"):
    app.add_middleware(
        CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
    )
mtx.start_metrics_server()
db.migrate()


@app.get("/health")
def health() -> dict:
    out = {"status": "ok", "slack": bot.status()}
    if tokens := github_tokens.status():
        out["github_tokens"] = tokens
    if teams := graphs.team_status():
        out["team_graphs"] = teams
    if problems := graphs.team_file_problems():
        out["team_graphs_file"] = problems
    return out


@app.post("/chat")
async def chat(body: ChatRequest) -> StreamingResponse:
    """Start or continue a conversation. See conversation.chat."""
    return _ndjson(conversation.chat(
        body.message,
        session_id=body.session_id, interface=body.interface,
        replace_history=body.replace_history, github_token=body.github_token,
        operator_id=body.operator_id, operator_name=body.operator_name, channel=body.channel,
    ))


@app.post("/chat/{session_id}/reply")
async def chat_reply(session_id: str, body: ReplyRequest) -> StreamingResponse:
    """Continue an existing chat with an operator reply, e.g. an answer to
    an ask_operator question."""
    session = await sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found or expired")
    return _ndjson(conversation.reply(
        session, body.content,
        operator_id=body.operator_id, operator_name=body.operator_name, channel=body.channel,
    ))


def _ndjson(chunks: AsyncGenerator[Chunk, None]) -> StreamingResponse:
    async def encode() -> AsyncGenerator[bytes, None]:
        async for c in chunks:
            yield (json.dumps(c.model_dump()) + "\n").encode()
    return StreamingResponse(encode(), media_type="application/x-ndjson")
