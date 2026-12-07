"""Which GitHub token to send with a request.

A site gives Sherlock one token per GitHub owner (an org or a user), as
files in GITHUB_TOKENS_DIR: each named after the owner and holding its
token, which is how a Kubernetes secret mounted as a volume looks. A file
named OWNER__REPO is used for that one repo instead. Any other URL gets
GITHUB_TOKEN. The folder is read on every lookup, so a token added or
replaced there is used without a restart.

Every response to a request made with one of these tokens is recorded, so
/health can say which tokens work and when they expire, without ever
showing a token.
"""

from __future__ import annotations

import logging
import os
import re
import time

import httpx

log = logging.getLogger(__name__)

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_TOKENS_DIR = os.environ.get("GITHUB_TOKENS_DIR", "")

DEFAULT = "default"
_OWNER_REPO = re.compile(
    r"^https?://(?:github\.com|raw\.githubusercontent\.com|api\.github\.com/repos)/([^/]+)/([^/?#]+)", re.I,
)
_seen: dict[str, dict] = {}


def _tokens() -> dict[str, str]:
    if not GITHUB_TOKENS_DIR:
        return {}
    try:
        names = os.listdir(GITHUB_TOKENS_DIR)
    except OSError as exc:
        log.warning("github: cannot read the tokens folder %s: %s", GITHUB_TOKENS_DIR, exc)
        return {}
    tokens = {}
    for name in names:
        # A mounted secret also holds ..data and dated folders; the keys are the plain names.
        path = os.path.join(GITHUB_TOKENS_DIR, name)
        if name.startswith(".") or not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                token = f.read().strip()
        except OSError:
            continue
        if token:
            tokens[name.lower()] = token
    return tokens


def _choose(url: str) -> tuple[str, str]:
    """(which token, the token) for a URL; which is the file name, or DEFAULT."""
    m = _OWNER_REPO.match(url)
    if m:
        owner, repo = m.group(1).lower(), m.group(2).lower()
        tokens = _tokens()
        for key in (f"{owner}__{repo}", owner):
            if key in tokens:
                return key, tokens[key]
    return DEFAULT, GITHUB_TOKEN


def token_for(url: str) -> str:
    return _choose(url)[1]


def auth(url: str) -> dict[str, str]:
    """The Authorization header for a request to url, or none."""
    token = token_for(url)
    return {"Authorization": f"Bearer {token}"} if token else {}


def record(url: str, response: httpx.Response) -> None:
    """Note what GitHub said to the token used for url."""
    key, token = _choose(url)
    if not token:
        return
    entry = _seen.setdefault(key, {})
    entry["checked_at"] = time.time()
    if response.status_code == 401:
        entry["works"] = False
    elif response.status_code < 400:
        entry["works"] = True
    expires = response.headers.get("github-authentication-token-expiration")
    if expires:
        entry["expires"] = expires


def status() -> dict[str, dict]:
    """Each configured token by name: whether it last worked, and when it expires. Never the token."""
    names = sorted(_tokens()) + ([DEFAULT] if GITHUB_TOKEN else [])
    out = {}
    for name in names:
        seen = _seen.get(name, {})
        out[name] = {
            "works": seen.get("works"),
            "expires": seen.get("expires"),
            "checked": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seen["checked_at"])) if "checked_at" in seen else None,
        }
    return out
