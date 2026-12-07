"""Pydantic models for Sherlock's API request/response shapes."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ReplyRequest(BaseModel):
    content: str
    operator_id: str = ""    # logged to the audit table against this exchange
    operator_name: str = ""
    channel: str = ""


class ChatRequest(BaseModel):
    message: str
    github_token: str = ""   # operator's PAT for private repo source fetching; never logged
    session_id: str = ""     # client-supplied id, e.g. slack:{channel}:{thread_ts};
                             # empty = server mints a UUID (web default)
    interface: str = "web"   # "web" | "slack"
    replace_history: bool = False  # Slack: message is the full re-fetched thread
                                   # transcript — replace session.history with it
                                   # rather than appending, since it's already
                                   # cumulative. Unused (append/seed) for web.
    operator_id: str = ""    # logged to the audit table against this exchange
    operator_name: str = ""
    channel: str = ""        # Slack channel name, resolved by slack/bot.py — empty for web
