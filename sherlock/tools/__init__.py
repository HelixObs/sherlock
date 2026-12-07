"""Sherlock tools — Claude API tool definitions and dispatch.

Usage:
    from sherlock.tools import DEFINITIONS, dispatch

    response = client.messages.create(..., tools=DEFINITIONS)
    result = await dispatch(tool_use.name, tool_use.input)
"""

from __future__ import annotations

from sherlock.tools import ask_operator, github, graphs, kb

DEFINITIONS: list[dict] = [
    *github.DEFINITIONS,
    *kb.DEFINITIONS,
    *graphs.DEFINITIONS,
    *ask_operator.DEFINITIONS,
]

# ask_operator has no handler — the loop interprets it
_HANDLERS: dict = {
    **github.HANDLERS,
    **kb.HANDLERS,
    **graphs.HANDLERS,
}


async def dispatch(name: str, args: dict) -> dict:
    """Call the named tool with the given arguments.

    Unknown tool names return an error dict rather than raising, so the
    agent can handle it gracefully.
    """
    handler = _HANDLERS.get(name)
    if handler is None:
        return {"error": f"unknown tool: {name!r}"}
    return await handler(**args)
