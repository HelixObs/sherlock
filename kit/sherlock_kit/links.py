"""Where a node's runbook and restart instructions may already be written down.

Teams rarely need to write these: they are on the site's wiki, in a repo's README, or in an
Ansible playbook. For each runnable node that has no `runbook` or no `deployment.start`, this
lists candidate links from three places, for a person to confirm:

- the site's knowledge base (`kb.sqlite3`, Sherlock's format): pages linked to the system's name,
  and runbook or operations pages that mention it;
- the README of the node's repo: sections about deploying, running, restarting or fixing it;
- the deploy repos the study read: playbooks and roles that name it.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from pathlib import Path

RUNNABLE = {"service", "web-app", "database", "queue", "operation"}
HOW = re.compile(r"restart|start|stop|deploy|running|run\b|operat|troubleshoot|runbook|recover|fix", re.I)
_PLAYBOOK = re.compile(r"(^|/)(playbooks?|roles|ansible)/.*\.ya?ml$|(^|/)[^/]*playbook[^/]*\.ya?ml$|(^|/)site\.ya?ml$")


def kb_path(repo: Path, given: str | None = None) -> Path | None:
    """The knowledge base to search: the file given, or the latest release of the `kb_repo` in
    graph.config.json, downloaded with gh into .cache/ (None when there is neither)."""
    if given:
        return Path(given)
    cfg = json.loads((repo / "graph.config.json").read_text()) if (repo / "graph.config.json").exists() else {}
    if not cfg.get("kb_repo"):
        return None
    dest = repo / ".cache"
    dest.mkdir(exist_ok=True)
    r = subprocess.run(["gh", "release", "download", "-R", cfg["kb_repo"], "-p", "kb.sqlite3", "-D", str(dest), "--clobber"],
                       capture_output=True, text=True)
    return dest / "kb.sqlite3" if r.returncode == 0 and (dest / "kb.sqlite3").exists() else None


def _names(node: dict, short: bool = False) -> list[str]:
    """What the system itself is called: name, id and deployment name; the repo's name only when
    the node is the repo's own system. With `short`, also the id without its system prefix
    (archiver-delete -> delete), which names runbook folders but is too generic for titles.
    Distinct, 3+ letters."""
    nid = node.get("id") or ""
    repo = (node.get("repo") or "").rstrip("/").rsplit("/", 1)[-1]
    names = [node.get("name"), nid, (node.get("deployment") or {}).get("name")]
    if short:
        names += [nid.split("-", i)[-1] for i in range(1, nid.count("-") + 1)]
    if repo and _norm(repo) in {_norm(x) for x in names if isinstance(x, str)}:
        names.append(repo)
    out = []
    for n in names:
        if isinstance(n, str) and len(n) >= 3 and _norm(n) not in [_norm(x) for x in out]:
            out.append(n)
    return out


def _norm(s: str) -> str:
    return re.sub(r"[\s_-]+", " ", s.lower()).strip()


def _named(text: str, names: list[str]) -> bool:
    """Whether a title or heading names the system, in any spelling (replicate-files matches
    "Replicate files")."""
    t = f" {_norm(re.sub(r'[^\w\s-]', ' ', text or ''))} "
    return any(f" {_norm(n)} " in t for n in names if len(_norm(n)) >= 3)


def _kb(db: sqlite3.Connection, names: list[str], limit: int = 3) -> list[dict]:
    out, seen = [], set()

    def add(ref, title, tier, why):
        if ref and ref not in seen and tier in (None, "", "runbook", "ops"):
            seen.add(ref)
            out.append({"ref": ref, "title": title, "from": "wiki", "why": why})

    has = lambda t: db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (t,)).fetchone()
    tiered = "tier" in [r[1] for r in db.execute("PRAGMA table_info(pages)")]
    tier = "tier" if tiered else "NULL"
    if has("entities") and has("entity_docs"):
        for n in names:
            for (ename,) in db.execute("SELECT name FROM entities WHERE lower(name)=lower(?) OR lower(aliases) LIKE ?",
                                       (n, f'%"{n.lower()}"%')):
                for ref, title, t in db.execute(
                        f"SELECT p.reference, p.title, {tier} FROM entity_docs d JOIN pages p ON p.title = d.doc_title "
                        f"WHERE d.entity_name = ? AND d.relevance = 'primary'", (ename,)):
                    add(ref, title, t, f"the knowledge base's page about {ename}")
    for n in names:
        if len(out) >= limit:
            break
        q = '"' + n.replace('"', "") + '"'
        try:
            rows = db.execute(f"SELECT reference, title, {tier} FROM pages WHERE pages MATCH ? ORDER BY rank LIMIT 20", (q,)).fetchall()
        except sqlite3.OperationalError:
            continue
        for ref, title, t in rows:
            if _named(title, names) and (t == "runbook" or HOW.search(title or "")):
                add(ref, title, t, f"a {t or 'wiki'} page whose title names it")
    return out[:limit]


def _anchor(heading: str) -> str:
    return re.sub(r"\s", "-", re.sub(r"[^\w\s-]", "", heading.strip().lower()))


def _readme(checkout: Path, web: str, names: list[str], own_repo: bool) -> list[dict]:
    """README sections on running it: any such section when the repo is the node's own system,
    otherwise only sections whose heading names it."""
    out = []
    for p in sorted(checkout.glob("README*")):
        for line in p.read_text(errors="replace").splitlines():
            m = re.match(r"#{1,4}\s+(.+?)\s*#*\s*$", line)
            if m and HOW.search(m.group(1)) and (own_repo or _named(m.group(1), names)):
                out.append({"ref": f"{web}/blob/HEAD/{p.name}#{_anchor(m.group(1))}", "title": f"{p.name}: {m.group(1)}",
                            "from": "readme", "why": "a README section on running it"})
    return out[:3]


def _playbooks(checkouts: dict[str, tuple[Path, str]], names: list[str]) -> list[dict]:
    out = []
    words = [re.compile(rf"(?<![\w-]){re.escape(n)}(?![\w-])", re.I) for n in names]
    for repo, (root, web) in checkouts.items():
        for p in sorted(root.rglob("*.y*ml")):
            rel = p.relative_to(root).as_posix()
            if not _PLAYBOOK.search(rel) or ".git/" in rel:
                continue
            text = p.read_text(errors="replace")
            if any(w.search(text) for w in words):
                out.append({"ref": f"{web}/blob/HEAD/{rel}", "title": f"{repo}: {rel}", "from": "ansible",
                            "why": "a playbook or role that names it"})
    return out[:3]


def runbook_folders(base: str) -> dict[str, str]:
    """The runbooks under `runbook_base` (a GitHub folder, one subfolder per operation), as
    normalised folder name -> link. Empty when it can't be listed."""
    m = re.match(r"https://github\.com/([^/]+/[^/]+)/tree/([^/]+)/(.+?)/?$", base or "")
    if not m:
        return {}
    repo, ref, path = m.groups()
    r = subprocess.run(["gh", "api", f"repos/{repo}/contents/{path}?ref={ref}", "--jq", '.[] | select(.type=="dir") | .name'],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return {}
    return {_norm(d): f"{base.rstrip('/')}/{d}" for d in r.stdout.split() if not d.startswith(("_", "."))}


def runbook_for(node: dict, folders: dict[str, str]) -> str | None:
    """The runbook folder named after the node (its name, or its id with or without the system
    prefix), for runnable nodes."""
    if node.get("kind") not in RUNNABLE or not folders:
        return None
    for n in _names(node, short=True):
        if _norm(n) in folders:
            return folders[_norm(n)]
    return None


def _in_folder(ref: str, base: str) -> bool:
    m = re.match(r"https://github\.com/([^/]+/[^/]+)/tree/[^/]+/(.+?)/?$", base or "")
    return bool(m) and re.match(rf"https://github\.com/{re.escape(m.group(1))}/(?:tree|blob)/[^/]+/{re.escape(m.group(2))}/", ref or "") is not None


def suggest(nodes: dict[str, dict], kb: Path | None, repos: dict[str, tuple[Path, str, str]], runbook_base: str = "") -> list[dict]:
    """For each runnable node missing a runbook or start link, the candidates found.
    `repos`: name -> (checkout, web URL, role) for the repos the study read. Runbooks under
    `runbook_base` belong to the operation they are named after, so they are never offered
    for another node."""
    db = sqlite3.connect(f"file:{kb}?mode=ro", uri=True) if kb and Path(kb).exists() else None
    deploy = {r: (p, w) for r, (p, w, role) in repos.items() if role == "deploy"}
    by_web = {w.rstrip("/"): p for p, w, _ in repos.values()}
    out = []
    for nid, n in sorted(nodes.items()):
        if n.get("kind") not in RUNNABLE:
            continue
        need_runbook = not n.get("runbook")
        need_start = not (n.get("deployment") or {}).get("start")
        if not (need_runbook or need_start):
            continue
        names = _names(n)
        wiki = [c for c in (_kb(db, names) if db else []) if not _in_folder(c["ref"], runbook_base)]
        checkout = by_web.get((n.get("repo") or "").rstrip("/"))
        own = _norm((n.get("repo") or "").rstrip("/").rsplit("/", 1)[-1]) in {_norm(x) for x in names}
        readme = _readme(checkout, n["repo"].rstrip("/"), names, own) if checkout else []
        plays = _playbooks(deploy, names)
        if need_runbook and (wiki or readme):
            out.append({"node": nid, "field": "runbook", "candidates": wiki + readme})
        if need_start and (plays or readme or wiki):
            out.append({"node": nid, "field": "deployment.start", "candidates": plays + readme + wiki})
    if db:
        db.close()
    return out
