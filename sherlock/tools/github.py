"""fetch_github_file — read a file on GitHub around a specific line."""

from __future__ import annotations

import logging
import re

import httpx

from sherlock.sources import github_tokens

log = logging.getLogger(__name__)

_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

# ── Tool implementations ──────────────────────────────────────────────────────

async def fetch_github_file(url: str, center_line: int, context_lines: int = 30,
                            _token: str = "") -> dict:
    """Fetch source code around a specific line from a GitHub file URL.

    Accepts either a GitHub blob URL
    (https://github.com/owner/repo/blob/ref/path/file.py)
    or a raw.githubusercontent.com URL.
    Returns the relevant lines with line numbers and the full file path.
    """
    raw_url = _to_raw_url(url)
    if raw_url is None:
        return {"error": f"cannot parse GitHub URL: {url!r}"}

    # Operator token takes precedence over the site's token for this repo.
    token = _token or github_tokens.token_for(raw_url)
    log.info("fetch_github_file %s token=%s", raw_url, "yes" if token else "NO TOKEN")
    headers = {**_HEADERS, **({"Authorization": f"Bearer {token}"} if token else {})}

    async with httpx.AsyncClient(timeout=10, headers=headers) as client:
        r = await client.get(raw_url)
        if not _token:
            github_tokens.record(raw_url, r)
        if r.status_code != 200:
            return {
                "error": f"HTTP {r.status_code} — could not fetch source file",
                "github_url": url,
                "raw_url": raw_url,
                "hint": "Show the operator the github_url as a markdown link so they can verify access.",
            }

    lines = r.text.splitlines()
    total = len(lines)
    start = max(0, center_line - 1 - context_lines)
    end   = min(total, center_line + context_lines)

    numbered = "\n".join(
        f"{i + 1:>5}  {'→ ' if i + 1 == center_line else '  '}{line}"
        for i, line in enumerate(lines[start:end], start=start)
    )
    return {
        "url":          url,
        "center_line":  center_line,
        "start_line":   start + 1,
        "end_line":     end,
        "total_lines":  total,
        "content":      numbered,
    }


# ── Helpers ───────────────────────────────────────────────────────────────────

def _to_raw_url(url: str) -> str | None:
    # Already a raw URL
    if "raw.githubusercontent.com" in url:
        return url
    # GitHub blob URL: https://github.com/owner/repo/blob/ref/path
    m = re.match(r"https?://github\.com/([^/]+/[^/]+)/blob/([^/]+)/(.+)", url)
    if m:
        return f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{m.group(3)}"
    return None


# ── Claude tool definitions ───────────────────────────────────────────────────

DEFINITIONS = [
    {
        "name": "fetch_github_file",
        "description": (
            "Fetch source code from a GitHub file URL, centred on a specific line. "
            "Use this to read the code at a GitHub permalink from a log, doc or traceback. "
            "Returns the file content with line numbers, ±context_lines around center_line."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "GitHub blob URL or raw.githubusercontent.com URL",
                },
                "center_line": {
                    "type": "integer",
                    "description": "Line number to centre the excerpt on (1-indexed)",
                },
                "context_lines": {
                    "type": "integer",
                    "description": "Lines of context to include above and below center_line (default 30)",
                },
            },
            "required": ["url", "center_line"],
        },
    },
]

HANDLERS = {"fetch_github_file": fetch_github_file}
