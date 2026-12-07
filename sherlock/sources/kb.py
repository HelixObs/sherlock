"""Sherlock's local knowledge-base cache, synced from GitHub releases.

The repo named by KB_REPO publishes kb.sqlite3 as a release asset on each
rebuild: an FTS5 `pages` table plus `entities`/`entity_docs` lookup tables,
which hold the KB's list of named systems and the docs about each. This
module downloads the latest release on first use and re-checks for a newer
one at most once per KB_REFRESH_INTERVAL_SECONDS, which is cheap enough to
check on every search_kb call rather than running a background refresh task.

Downloads go through the GitHub API (not the public browser_download_url),
so a private KB repo works, with the token sherlock.sources.github_tokens
picks for KB_REPO. With KB_REPO unset there is no knowledge base.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time

import httpx

from sherlock.sources import github_tokens

log = logging.getLogger(__name__)

KB_REPO = os.environ.get("KB_REPO", "")
KB_CACHE_PATH = os.environ.get("KB_CACHE_PATH", "/tmp/kb.sqlite3")
KB_REFRESH_INTERVAL_SECONDS = int(os.environ.get("KB_REFRESH_INTERVAL_SECONDS", 3600))

_JSON_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

# Process-global — deliberately module state, not a class. Sherlock runs
# as a single-process FastAPI app; there's no multi-instance cache to keep
# in sync.
_state = {"tag": None, "checked_at": 0.0}


def version() -> str | None:
    """The KB release tag currently loaded, for the audit log."""
    return _state["tag"]


async def _latest_release() -> dict | None:
    if not KB_REPO:
        log.warning("kb: KB_REPO is not set, so there is no knowledge base")
        return None
    url = f"https://api.github.com/repos/{KB_REPO}/releases/latest"
    headers = {**_JSON_HEADERS, **github_tokens.auth(url)}
    async with httpx.AsyncClient(timeout=15, headers=headers, follow_redirects=True) as client:
        r = await client.get(url)
    github_tokens.record(url, r)
    if r.status_code != 200:
        log.warning("kb: failed to check latest release: HTTP %d", r.status_code)
        return None
    return r.json()


async def ensure_fresh() -> bool:
    """Download kb.sqlite3 if missing, or re-check for a newer release if
    the last check was more than KB_REFRESH_INTERVAL_SECONDS ago. No-op
    otherwise. Returns True if a usable cached file exists afterward.

    A GitHub hiccup never blocks queries against an already-cached copy —
    only a cold start with no cache at all and no reachable GitHub fails.
    """
    now = time.time()
    have_cache = os.path.exists(KB_CACHE_PATH)
    if have_cache and now - _state["checked_at"] < KB_REFRESH_INTERVAL_SECONDS:
        return True

    release = await _latest_release()
    if release is None:
        # Keep serving the cached copy, and count this as the hour's check
        # so a GitHub outage doesn't make every question wait on the
        # timeout. With no copy at all, the next question retries.
        if have_cache:
            _state["checked_at"] = now
        return have_cache

    _state["checked_at"] = now
    tag = release.get("tag_name", "")
    if tag == _state["tag"] and have_cache:
        return True  # already have this exact release cached

    asset = next((a for a in release.get("assets", []) if a["name"] == "kb.sqlite3"), None)
    if asset is None:
        log.warning("kb: release %s has no kb.sqlite3 asset", tag)
        return have_cache

    headers = {
        "Accept": "application/octet-stream",
        **github_tokens.auth(asset["url"]),
    }
    # GitHub's asset download redirects to a signed, time-limited blob URL —
    # follow_redirects is required or this returns the 302 itself, not data.
    async with httpx.AsyncClient(timeout=60, headers=headers, follow_redirects=True) as client:
        r = await client.get(asset["url"])
        if r.status_code != 200:
            log.warning("kb: failed to download asset for %s: HTTP %d", tag, r.status_code)
            return have_cache
        # Write to a temp path and atomically swap in — a reader connecting
        # mid-download must never see a truncated/corrupt sqlite file.
        tmp_path = KB_CACHE_PATH + ".tmp"
        with open(tmp_path, "wb") as f:
            f.write(r.content)
        os.replace(tmp_path, KB_CACHE_PATH)

    _state["tag"] = tag
    log.info("kb: refreshed to release %s (%d bytes)", tag, len(r.content))
    return True


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{KB_CACHE_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _quote_fts_query(query: str) -> str:
    """Quote hyphenated terms for FTS5, which otherwise mis-parses them —
    e.g. "db-01" must become '"db-01"'."""
    return " ".join(f'"{w}"' if "-" in w else w for w in query.split())


def _quote_fts_query_or(query: str) -> str:
    """Same quoting as _quote_fts_query, but OR-joined instead of the bare
    space FTS5 reads as an implicit AND. A verbose, natural-language query
    like "ingest postgres mongodb nfs replication cron" requires all six
    words to co-occur in one page under AND -- almost nothing will, even
    when a page is clearly relevant and matches four or five of them. See
    search()'s AND-first-then-OR-fallback for why this is only a fallback,
    not the default: AND's precision is worth keeping whenever it actually
    finds something."""
    return " OR ".join(f'"{w}"' if "-" in w else w for w in query.split())


# Search order by tier. `archive` is record-keeping (operator logs and the
# like): there can be hundreds of such pages, enough to crowd out the
# runbooks a "how do I" question needs, but they are real precedent for an
# unusual failure, so they are a last resort rather than dropped.
_CURRENT_TIERS = ("runbook", "ops")
_FALLBACK_TIERS = ("reference", "archive")


# FTS5 rank is negative (lower is better), so scaling it up boosts a runbook
# over an ops page that matches about as well, without letting a weak
# runbook match beat a strong one.
_RUNBOOK_BOOST_SQL = "rank * (CASE tier WHEN 'runbook' THEN 1.5 ELSE 1 END)"


def _has_tiers(conn: sqlite3.Connection) -> bool:
    return "tier" in [d[0] for d in conn.execute("SELECT * FROM pages LIMIT 0").description]


def _fts_search(conn: sqlite3.Connection, query: str, top_k: int) -> list[dict]:
    """Full-text search with an AND-first, OR-fallback strategy.

    An exact AND match (every word must co-occur in the same page) is tried
    first -- it's the most precise result when it finds anything, since
    FTS5's rank naturally favors pages matching more/rarer terms. But a
    verbose multi-word query (the natural style a model tends to write --
    e.g. "ingest postgres mongodb nfs replication cron") requires ALL of
    those words to appear in one page under AND, which almost nothing will
    satisfy even when a page is clearly relevant and matches most of them.
    Falling back to OR only when AND finds literally nothing preserves
    AND's precision whenever it works, while still surfacing something for
    exactly the queries that were previously returning zero results and
    forcing the model into repeated, costly retries.

    Pages carry a tier set when the KB is built: runbook and ops pages are
    searched first, then reference pages (older or non-operations), then
    archive pages, each only when nothing earlier matched.
    """
    tiered = _has_tiers(conn)
    columns = "title, source, reference, snippet(pages, 1, '**', '**', '...', 24) AS excerpt"
    if tiered:
        columns += ", tier, edited"

    def _run(fts_query: str, tiers: tuple[str, ...] = (), order: str = "rank") -> list[dict]:
        where = f"AND tier IN ({','.join('?' * len(tiers))})" if tiers else ""
        cur = conn.execute(
            f"SELECT {columns} FROM pages WHERE pages MATCH ? {where} ORDER BY {order} LIMIT ?",
            (fts_query, *tiers, top_k),
        )
        return [{**dict(row), "excerpt": redact(row["excerpt"] or "")} for row in cur.fetchall()]

    def _search(fts_query: str) -> list[dict]:
        if not tiered:
            return _run(fts_query)
        results = _run(fts_query, _CURRENT_TIERS, _RUNBOOK_BOOST_SQL)
        for tier in _FALLBACK_TIERS:
            if results:
                break
            results = _run(fts_query, (tier,))
        return results

    results = _search(_quote_fts_query(query))
    if not results and len(query.split()) > 1:
        results = _search(_quote_fts_query_or(query))
    return results


def _name_with_docs(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    docs = conn.execute(
        "SELECT doc_title, relevance FROM entity_docs WHERE entity_name = ? "
        "ORDER BY relevance",  # "primary" sorts before "secondary"
        (row["name"],),
    ).fetchall()
    # Same last resort as search: archive pages can outnumber a name's real
    # docs, so they are dropped unless they are all it has.
    archived = set()
    if docs and _has_tiers(conn):
        titles = [d["doc_title"] for d in docs]
        archived = {r[0] for r in conn.execute(
            f"SELECT title FROM pages WHERE tier = 'archive' AND title IN ({','.join('?' * len(titles))})",
            titles,
        )}
    kept = [d for d in docs if d["doc_title"] not in archived] or docs
    return {
        "name": row["name"],
        "kind": row["entity_type"],
        "aliases": row["aliases"],
        "docs": [dict(d) for d in kept],
    }


async def search(query: str, top_k: int = 5) -> dict:
    """Full-text search over pages, plus a lookup of the raw query string
    in the KB's list of named systems — a query like "db-01" or
    "ingest-api" is often itself a name, not just search terms.

    Names are deliberately NOT fuzzy-matched. Normalizing separators and
    substring matching against aliases can't cover every phrasing (a
    question about "actions" shares no substring with "action_rules").
    Instead, on an exact name/alias miss with no page results, this
    returns every known name and kind as `known_names`, and the model,
    which understands the question, picks the right one (see search_kb's
    tool description).

    The SQL reads the KB's schema, whose tables are called entities and
    entity_docs; nothing outside this module uses that word.
    """
    if not await ensure_fresh():
        return {
            "results": [],
            "note": "Knowledge base unavailable — no cached copy and could not reach GitHub to fetch one.",
        }

    conn = _connect()
    try:
        results = _fts_search(conn, query, top_k)

        name_row = conn.execute(
            "SELECT name, entity_type, aliases FROM entities "
            "WHERE name = ? COLLATE NOCASE "
            "OR EXISTS (SELECT 1 FROM json_each(aliases) WHERE value = ? COLLATE NOCASE)",
            (query, query),
        ).fetchone()

        match = None
        known_names = None
        if name_row is not None:
            match = _name_with_docs(conn, name_row)
        elif not results:
            # Only worth the full ~285-name, ~14KB list when page search
            # also came up empty; otherwise it's re-billed on every later
            # turn for nothing.
            known_names = [
                {"name": row["name"], "kind": row["entity_type"]}
                for row in conn.execute("SELECT name, entity_type FROM entities ORDER BY name")
            ]
    finally:
        conn.close()

    out: dict = {"results": results}
    if match is not None:
        out["match"] = match
    elif known_names:
        out["known_names"] = known_names
        out["note"] = (
            "No exact name/alias match for this query. known_names above is the "
            "full list known to the knowledge base — if one clearly relates to the question "
            "(the alias list can't anticipate every phrasing), call search_kb again with that "
            "exact name. If more than one plausibly fits and it actually changes the answer, "
            "ask the operator which one they mean rather than guessing."
        )
    if not results and match is None:
        out["note"] = "No matches — do not answer from general knowledge, say this isn't documented."

    # Titles and the matched name only, so `kubectl logs` shows what a call
    # matched (and spots a wasted repeat query) without logging content.
    if match is not None:
        matched = f"name={match['name']!r}"
    elif known_names:
        matched = f"no name match, {len(known_names)} known_names offered"
    else:
        matched = "no name match"
    titles = [r["title"] for r in results]
    log.info("search(%r) -> %s; %d page result(s): %s", query, matched, len(results), titles)
    return out


READ_MAX_CHARS = int(os.environ.get("KB_READ_MAX_CHARS", 8000))

# The KB is sanitized at build time, but some credentials got through (CLI
# password flags, password= lines). Everything the KB returns passes this
# as well, so a value never reaches the model even when the build missed it.
_REDACTED = "[REDACTED]"
_SECRET_PATTERNS = [
    (re.compile(r"-[Uu]\s+\S+(\s+-[Pp]\s*)\S+"), "-U " + _REDACTED + r"\1" + _REDACTED),
    (re.compile(r"(?i)(\bpass(?:word|wd)?\s*[:=]\s*)\S+"), r"\1" + _REDACTED),
    (re.compile(r"(?i)(\b(?:token|api[_-]?key|secret)\s*[:=]\s*['\"]?)[A-Za-z0-9_\-./+]{8,}"), r"\1" + _REDACTED),
    (re.compile(r"(://[^/\s:@]+:)[^/\s@]+@"), r"\1" + _REDACTED + "@"),
]


def redact(text: str) -> str:
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def _page_of(reference: str) -> str:
    return reference.split("#", 1)[0]


async def read(reference: str) -> dict:
    """The full text of a knowledge-base entry, by the reference URL a
    search returned. A reference with a #section gives that section; one
    without gives every section of the page in order. Capped at
    READ_MAX_CHARS, with `truncated` set when it was cut."""
    if not await ensure_fresh():
        return {"error": "Knowledge base unavailable — no cached copy and could not reach GitHub to fetch one."}

    conn = _connect()
    try:
        rows = []
        if "#" in reference:
            rows = conn.execute(
                "SELECT title, reference, content FROM pages WHERE reference = ?", (reference,)
            ).fetchall()
        if not rows:
            page = _page_of(reference)
            rows = conn.execute(
                "SELECT title, reference, content FROM pages "
                "WHERE reference = ? OR reference LIKE ? ESCAPE '\\' ORDER BY rowid",
                (page, page.replace("%", r"\%").replace("_", r"\_") + "#%"),
            ).fetchall()
    finally:
        conn.close()

    if not rows:
        return {"error": f"No knowledge-base entry with reference {reference!r}. "
                         "Use a reference exactly as search_kb returned it."}

    text = redact("\n\n".join(f"## {r['title']}\n{r['content']}" for r in rows))
    out = {"reference": reference, "sections": [r["title"] for r in rows], "content": text[:READ_MAX_CHARS]}
    if len(text) > READ_MAX_CHARS:
        out["truncated"] = True
        out["note"] = ("Cut at the length limit. Read a single section by its "
                       "reference for the rest.")
    log.info("read(%r) -> %d section(s), %d chars", reference, len(rows), len(text))
    return out
