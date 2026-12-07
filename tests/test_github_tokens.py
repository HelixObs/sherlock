"""sherlock.sources.github_tokens: one token per GitHub owner, from a folder."""

from __future__ import annotations

import json

import pytest
import respx
from httpx import Response

from sherlock.sources import github_tokens
from sherlock.tools.github import fetch_github_file


@pytest.fixture
def tokens(tmp_path, monkeypatch):
    """A folder laid out like a mounted Kubernetes secret."""
    (tmp_path / "..data").mkdir()
    (tmp_path / "..data" / "acme").write_text("from-data-dir")
    (tmp_path / ".hidden").write_text("nope")
    (tmp_path / "acme").write_text("acme-token\n")
    (tmp_path / "Beta-Org").write_text("beta-token")
    (tmp_path / "beta-org__special").write_text("special-token")
    monkeypatch.setattr(github_tokens, "GITHUB_TOKENS_DIR", str(tmp_path))
    monkeypatch.setattr(github_tokens, "GITHUB_TOKEN", "default-token")
    return tmp_path


@pytest.mark.parametrize("url, token", [
    ("https://github.com/acme/repo/blob/main/a.py", "acme-token"),
    ("https://raw.githubusercontent.com/ACME/repo/main/a.py", "acme-token"),
    ("https://api.github.com/repos/acme/repo/releases/latest", "acme-token"),
    ("https://github.com/beta-org/anything/releases/download/v1/graph.json", "beta-token"),
    ("https://github.com/beta-org/special/blob/main/x.md", "special-token"),
    ("https://github.com/someone-else/repo/blob/main/a.py", "default-token"),
    ("https://systems.example.org/graph.json", "default-token"),
])
def test_token_is_chosen_by_owner_then_repo(tokens, url, token):
    assert github_tokens.token_for(url) == token


def test_a_token_added_later_is_used_without_a_restart(tokens):
    url = "https://github.com/gamma/repo/blob/main/a.py"
    assert github_tokens.token_for(url) == "default-token"
    (tokens / "gamma").write_text("gamma-token")
    assert github_tokens.token_for(url) == "gamma-token"


def test_no_folder_and_no_token_sends_no_header(monkeypatch):
    assert github_tokens.auth("https://github.com/acme/repo/blob/main/a.py") == {}


def test_status_records_what_github_said_and_never_the_token(tokens):
    url = "https://api.github.com/repos/acme/repo/releases/latest"
    github_tokens.record(url, Response(200, headers={"github-authentication-token-expiration": "2027-06-01 00:00:00 UTC"}))
    github_tokens.record("https://github.com/beta-org/x/blob/main/a", Response(401))

    status = github_tokens.status()

    assert set(status) == {"acme", "beta-org", "beta-org__special", "default"}
    assert status["acme"]["works"] is True and status["acme"]["expires"] == "2027-06-01 00:00:00 UTC"
    assert status["beta-org"]["works"] is False
    assert status["default"]["works"] is None
    assert all(t not in json.dumps(status) for t in ("acme-token", "beta-token", "special-token", "default-token"))


@pytest.mark.asyncio
@respx.mock
async def test_fetch_github_file_uses_the_owners_token(tokens):
    route = respx.get("https://raw.githubusercontent.com/acme/repo/main/a.py").mock(
        return_value=Response(200, text="one\ntwo\n"))

    result = await fetch_github_file("https://github.com/acme/repo/blob/main/a.py", 1)

    assert result["total_lines"] == 2
    assert route.calls.last.request.headers["authorization"] == "Bearer acme-token"
    assert github_tokens.status()["acme"]["works"] is True


@pytest.mark.asyncio
@respx.mock
async def test_an_operators_own_token_wins_and_is_not_recorded(tokens):
    route = respx.get("https://raw.githubusercontent.com/acme/repo/main/a.py").mock(return_value=Response(401))

    await fetch_github_file("https://github.com/acme/repo/blob/main/a.py", 1, _token="operator-token")

    assert route.calls.last.request.headers["authorization"] == "Bearer operator-token"
    assert github_tokens.status()["acme"]["works"] is None
