"""Tests for Sherlock investigation tools (HTTP calls mocked with respx)."""

from __future__ import annotations

import json

import pytest
import respx
from httpx import Response

from sherlock.tools import dispatch
from sherlock.tools.github import _to_raw_url, fetch_github_file


# ── github.py ─────────────────────────────────────────────────────────────────

def test_to_raw_url_blob():
    url = _to_raw_url("https://github.com/example-org/example-repo/blob/main/simulate.py")
    assert url == "https://raw.githubusercontent.com/example-org/example-repo/main/simulate.py"


def test_to_raw_url_already_raw():
    raw = "https://raw.githubusercontent.com/example-org/example-repo/main/simulate.py"
    assert _to_raw_url(raw) == raw


def test_to_raw_url_invalid():
    assert _to_raw_url("https://example.com/not-github") is None


@respx.mock
async def test_fetch_github_file_returns_excerpt():
    content = "\n".join(f"line {i}" for i in range(1, 101))
    respx.get("https://raw.githubusercontent.com/example-org/example-repo/main/simulate.py").mock(
        return_value=Response(200, text=content)
    )
    result = await fetch_github_file(
        "https://github.com/example-org/example-repo/blob/main/simulate.py",
        center_line=50,
        context_lines=5,
    )
    assert "error" not in result
    assert result["center_line"] == 50
    assert "→" in result["content"]   # center line marked


@respx.mock
async def test_fetch_github_file_http_error():
    respx.get("https://raw.githubusercontent.com/example-org/example-repo/main/simulate.py").mock(
        return_value=Response(404)
    )
    result = await fetch_github_file(
        "https://github.com/example-org/example-repo/blob/main/simulate.py",
        center_line=10,
    )
    assert "error" in result


# ── dispatch ──────────────────────────────────────────────────────────────────

async def test_dispatch_unknown_tool():
    result = await dispatch("nonexistent_tool", {})
    assert "error" in result


@respx.mock
async def test_dispatch_routes_correctly():
    respx.get("https://raw.githubusercontent.com/example-org/example-repo/main/run.py").mock(
        return_value=Response(200, text="line1\nline2\n")
    )
    result = await dispatch("fetch_github_file", {
        "url": "https://github.com/example-org/example-repo/blob/main/run.py", "center_line": 1,
    })
    assert "error" not in result
