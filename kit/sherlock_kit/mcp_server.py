"""The study loop as MCP tools, for Claude Code, Antigravity, Cursor and other agents."""

from __future__ import annotations

import json
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from sherlock_kit.engine import Study


def main(workdir: Path):
    mcp = MCPServer("sherlock-kit")

    @mcp.tool()
    def status() -> str:
        """Where the current study stands: units, cards done, open gaps, questions for the user."""
        return json.dumps(Study(workdir).status(), indent=1)

    @mcp.tool()
    def next_task() -> str:
        """The next task in the study, with instructions and context. Do it, then call submit."""
        return json.dumps(Study(workdir).next_task(), indent=1)

    @mcp.tool()
    def submit(task_id: str, result: dict) -> str:
        """Submit a task's result as the JSON object its instructions describe. Errors say what to fix."""
        return json.dumps(Study(workdir).submit(task_id, result), indent=1)

    @mcp.tool()
    def answer(question_id: int, text: str) -> str:
        """Record the user's answer to a question from an ask_human task."""
        return json.dumps(Study(workdir).answer(question_id, text), indent=1)

    @mcp.tool()
    def export(into: str = "") -> str:
        """Write the graph nodes and cards in the System Explorer format into the destination repo."""
        st = Study(workdir)
        target = Path(into or st.s.get("into") or workdir / "graph")
        return f"wrote {len(st.export(target))} files under {target}"

    mcp.run()
