"""Loop-control output tools.

These tools signal to the agent loop what to do next rather than fetch
anything.

ask_operator — pauses for a targeted operator question
"""

from __future__ import annotations

DEFINITIONS = [
    {
        "name": "ask_operator",
        "description": (
            "Ask the operator a specific, targeted question when you cannot proceed without "
            "information that is not available from tools. "
            "Use this sparingly — exhaust the other tools first. "
            "Ask one focused question, not multiple at once."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The specific question for the operator",
                },
                "context": {
                    "type": "string",
                    "description": "Brief explanation of why you need this information and what you've already ruled out",
                },
            },
            "required": ["question", "context"],
        },
    },
]

# These tools have no Python handlers — the loop interprets them directly.
HANDLERS: dict = {}
