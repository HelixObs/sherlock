"""Sherlock's copy of the site's system graphs.

A system graph is JSON with a `nodes` list (services, operations,
databases, storage, hosts, sites, ...) and how they connect: depends_on,
flows_to and runs_on. EXPLORER_GRAPH_URL points at the System Explorer
graph, CODE_GRAPH_URL at an optional graph generated from the code, which
has the detail the Explorer leaves out (queues, paths, databases, calls
between repos). This module fetches each on first use and re-checks at
most once per EXPLORER_REFRESH_INTERVAL_SECONDS, the same way sherlock.sources.kb
handles kb.sqlite3. A failed refresh keeps serving the last copy; an
unset URL means that graph is not available.

TEAM_GRAPHS_FILE lists team graphs, one per line: a name, then a URL. Each
team that runs part of the site publishes its own graph, and Sherlock
merges them into the Explorer graph on every refresh. Each is checked with
formats/check_graph.py first, the same checker teams run. A team graph
that fails, or can't be fetched, is replaced by its last good copy (kept in SHERLOCK_DATA_DIR, so a restart doesn't lose it) or left
out. A reference to a node that no graph has is dropped. team_status() says
what happened to each, for /health.

A URL of the form https://github.com/OWNER/REPO/releases/download/TAG/FILE
(or .../releases/latest/download/FILE) is fetched through the GitHub API
with the token sherlock.sources.github_tokens picks for OWNER, so a graph
can be a release asset of a private repo.
"""

from __future__ import annotations

import asyncio
import heapq
import json
import logging
import os
import re
import time

import httpx

from sherlock.sources import check_graph, github_tokens

log = logging.getLogger(__name__)

EXPLORER_GRAPH_URL = os.environ.get("EXPLORER_GRAPH_URL", "")
EXPLORER_PAGE_URL = os.environ.get("EXPLORER_PAGE_URL", "")
EXPLORER_PAGE_GRAPH_URL = os.environ.get("EXPLORER_PAGE_GRAPH_URL", "")
EXPLORER_GRAPH_SOURCE_URL = os.environ.get("EXPLORER_GRAPH_SOURCE_URL", "")
CODE_GRAPH_URL = os.environ.get("CODE_GRAPH_URL", "")
CODE_GRAPH_SOURCE_URL = os.environ.get("CODE_GRAPH_SOURCE_URL", "")
EXPLORER_REFRESH_INTERVAL_SECONDS = int(os.environ.get("EXPLORER_REFRESH_INTERVAL_SECONDS", 3600))
_DATA_DIR = os.environ.get("SHERLOCK_DATA_DIR", "")
TEAM_GRAPHS_DIR = os.path.join(_DATA_DIR, "team-graphs") if _DATA_DIR else ""
TEAM_GRAPHS_FILE = os.environ.get("TEAM_GRAPHS_FILE", "")

_RELEASE_ASSET = re.compile(
    r"^https://github\.com/([^/]+/[^/]+)/releases/(?:download/([^/]+)|latest/download)/([^/]+)$"
)
_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

GRAPHS = ("explorer", "code", "page")
_state: dict = {name: {"graph": None, "checked_at": 0.0} for name in GRAPHS}
_locks = {name: asyncio.Lock() for name in GRAPHS}
# team name → what the last merge did with its graph; see team_status().
_teams: dict[str, dict] = {}
# team name → (when it was fetched, its last graph that passed the check)
_last_good: dict[str, tuple[str, dict]] = {}
# what was wrong with TEAM_GRAPHS_FILE itself at the last merge
_team_file_problems: list[str] = []


async def graph(name: str = "explorer") -> dict | None:
    if name == "explorer" and EXPLORER_PAGE_GRAPH_URL:
        await graph("page")  # which nodes the Explorer page shows, for its links
    state = _state[name]
    url = {"explorer": EXPLORER_GRAPH_URL, "code": CODE_GRAPH_URL, "page": EXPLORER_PAGE_GRAPH_URL}[name]
    if not url:
        return None
    if _fresh(state):
        return state["graph"]
    async with _locks[name]:
        if _fresh(state):  # another caller refreshed it while this one waited
            return state["graph"]
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            data, problem = await _get_graph(client, url)
            if data is not None and name == "explorer" and TEAM_GRAPHS_FILE:
                try:
                    data = await _with_teams(client, data)
                except Exception:
                    log.exception("explorer: merging the team graphs failed; using the site graph alone")
        if data is not None:
            data["graph"] = name
            state["graph"] = data
            log.info("explorer: loaded %s graph, %d nodes (generated %s)", name, len(data["nodes"]), data.get("generated"))
        else:
            log.warning("explorer: failed to fetch %s graph: %s", name, problem)
        state["checked_at"] = time.time()
    return state["graph"]


def _fresh(state: dict) -> bool:
    return state["graph"] is not None and time.time() - state["checked_at"] < EXPLORER_REFRESH_INTERVAL_SECONDS


async def _get_graph(client: httpx.AsyncClient, url: str) -> tuple[dict | None, str]:
    """(the graph, or None and what went wrong)."""
    try:
        r = await _fetch(client, url)
    except httpx.HTTPError as exc:
        return None, f"could not reach it ({exc.__class__.__name__})"
    if r.status_code != 200:
        return None, f"fetching it returned HTTP {r.status_code}"
    try:
        data = r.json()
    except ValueError:
        return None, "it is not JSON"
    if not isinstance(data, dict) or not isinstance(data.get("nodes"), list):
        return None, "it has no nodes list"
    return data, ""


async def _fetch(client: httpx.AsyncClient, url: str) -> httpx.Response:
    m = _RELEASE_ASSET.match(url)
    if not m or not github_tokens.token_for(url):
        return await client.get(url)
    repo, tag, name = m.groups()
    release_url = f"https://api.github.com/repos/{repo}/releases/" + (f"tags/{tag}" if tag else "latest")
    auth = github_tokens.auth(url)
    r = await client.get(release_url, headers={**auth, "Accept": "application/vnd.github+json"})
    github_tokens.record(url, r)
    if r.status_code != 200:
        return r
    asset = next((a for a in r.json().get("assets", []) if a["name"] == name), None)
    if asset is None:
        return httpx.Response(404, request=r.request)
    # The asset URL redirects to a signed blob URL; the client follows it.
    return await client.get(asset["url"], headers={**auth, "Accept": "application/octet-stream"})


# ── Team graphs ───────────────────────────────────────────────────────────────

def read_team_list(path: str) -> tuple[list[tuple[str, str]], list[str]]:
    """([(name, graph URL)], problems) from a team graphs file.

    One team per line: its name (lowercase kebab-case), then the URL of its
    graph.json, separated by spaces. Blank lines and lines starting with #
    are skipped.
    """
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return [], []  # a site with no team graphs
    except OSError as exc:
        return [], [f"can't read {path} ({exc.strerror or exc.__class__.__name__})"]
    teams: list[tuple[str, str]] = []
    problems: list[str] = []
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 2:
            problems.append(f"line {n}: expected a name and a URL, separated by spaces")
        elif not _NAME.match(parts[0]):
            problems.append(f"line {n}: {parts[0]!r} must be lowercase kebab-case")
        elif any(parts[0] == t for t, _ in teams):
            problems.append(f"line {n}: {parts[0]} is listed twice")
        elif not re.match(r"^https?://", parts[1]):
            problems.append(f"line {n}: the graph must be an http(s) URL")
        else:
            teams.append((parts[0], parts[1]))
    return teams, problems


async def _with_teams(client: httpx.AsyncClient, site: dict) -> dict:
    """The site graph with every team graph in TEAM_GRAPHS_FILE merged in."""
    teams, fetched_at = [], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    registry, file_problems = read_team_list(TEAM_GRAPHS_FILE)
    for problem in file_problems:
        log.warning("explorer: %s: %s", TEAM_GRAPHS_FILE, problem)
    results = await asyncio.gather(*(_get_graph(client, url) for _, url in registry))
    status: dict[str, dict] = {}
    for (name, url), (fresh, problem) in zip(registry, results):
        status[name] = {"graph": url, "problems": [problem] if problem else []}
        good = _load_last_good(name)
        candidates = []
        if fresh is not None:
            candidates.append(("latest", fetched_at, fresh))
        if good and (fresh is None or good[1] != fresh):
            candidates.append(("last good copy", good[0], good[1]))
        teams.append((name, candidates))

    merged, outcome = merge(site, [(n, [c[2] for c in cands]) for n, cands in teams])
    for name, cands in teams:
        chosen, problems, dropped = outcome[name]
        st = status[name]
        st["problems"] = (st["problems"] + [f"{cands[i][0]}: {msg}" for i, msg in problems])[:10]
        st["dropped"] = dropped[:10]
        if chosen is None:
            st["state"] = "left out"
            st["nodes"] = 0
            log.warning("explorer: team graph %s left out: %s", name, "; ".join(st["problems"][:3]))
            continue
        label, when, g = cands[chosen]
        st["nodes"] = len(g["nodes"])
        st["fetched"] = when
        if label == "latest":
            st["state"] = "current"
            _save_last_good(name, when, g)
        else:
            st["state"] = "last good copy"
            log.warning("explorer: team graph %s: using its last good copy from %s: %s",
                        name, when, "; ".join(st["problems"][:3]))
    _teams.clear()
    _teams.update(status)
    _team_file_problems[:] = file_problems
    return merged


def merge(site: dict, teams: list[tuple[str, list[dict]]]) -> tuple[dict, dict]:
    """Merge team graphs into the site graph.

    teams lists each team with its candidate graphs, best first (the latest,
    then the last good copy). Returns the merged graph, and for each team:
    (the index of the candidate used, or None), the problems that ruled the
    others out, and the references that were dropped. A team graph is ruled
    out if it reuses an id the site graph or an earlier team already has, or
    if the merged graph fails the reviewed check on one of its nodes. A
    reference to a node that no graph has is dropped, so one team left out
    doesn't take the teams that point at it down too.
    """
    candidates = dict(teams)
    choice = {name: (0 if cands else None) for name, cands in teams}
    problems: dict[str, list[tuple[int, str]]] = {name: [] for name, _ in teams}

    def rule_out(name: str, why: list[str]) -> None:
        problems[name] += [(choice[name], w) for w in why]
        choice[name] = choice[name] + 1 if choice[name] + 1 < len(candidates[name]) else None

    while True:
        owner = {n["id"]: None for n in site["nodes"] if isinstance(n, dict) and "id" in n}
        nodes = [dict(n) for n in site["nodes"]]
        clash = None
        for name, cands in teams:
            if choice[name] is None:
                continue
            team_nodes = cands[choice[name]]["nodes"]
            bad = [n.get("id") if isinstance(n, dict) else n for n in team_nodes
                   if not isinstance(n, dict) or not isinstance(n.get("id"), str) or not _NAME.match(n["id"])]
            if bad:
                clash = (name, [f"has nodes without a lowercase kebab-case id: {', '.join(map(repr, bad[:10]))}"])
                break
            taken = sorted({n["id"] for n in team_nodes if n["id"] in owner})
            if taken:
                clash = (name, [f"uses ids the site graph or another team already has: {', '.join(taken[:10])}"])
                break
            for n in team_nodes:
                owner[n.get("id")] = name
                nodes.append(dict(n))
        if clash:
            rule_out(*clash)
            continue

        dropped: dict[str, list[str]] = {name: [] for name, _ in teams}
        unplaced = set()
        for n in nodes:
            team = owner.get(n.get("id"))
            for field in ("depends_on", "flows_to"):
                edges = n.get(field)
                if not isinstance(edges, list):
                    continue
                kept = [e for e in edges if not isinstance(e, dict) or e.get("target") in owner]
                for e in edges:
                    if e not in kept:
                        dropped.setdefault(team, []).append(f"{n['id']}: {field} {e.get('target')!r}, which no graph has")
                n[field] = kept
            if n.get("runs_on") and n["runs_on"] not in owner:
                dropped.setdefault(team, []).append(f"{n['id']}: runs_on {n['runs_on']!r}, which no graph has")
                del n["runs_on"]
                unplaced.add(n["id"])

        errors, _ = check_graph.check({"nodes": nodes})
        by_team: dict[str, list[str]] = {}
        for err in errors:
            ids = _ids_in(err)
            if any(i in unplaced for i in ids) and "missing runs_on" in err:
                continue
            for team in {owner.get(i) for i in ids} - {None}:
                by_team.setdefault(team, []).append(err)
            if not ids or all(owner.get(i) is None for i in ids):
                log.warning("explorer: site graph: %s", err)
        if not by_team:
            break
        for team, errs in by_team.items():
            rule_out(team, errs)

    merged = {k: v for k, v in site.items() if k != "nodes"}
    merged["nodes"] = nodes
    merged["node_teams"] = {i: t for i, t in owner.items() if t}
    return merged, {name: (choice[name], problems[name], dropped.get(name, [])) for name, _ in teams}


def _ids_in(error: str) -> list[str]:
    """The node ids a checker message is about."""
    if error.startswith("runs_on loop: "):
        return error[len("runs_on loop: "):].split(" → ")
    head = error.split(":", 1)[0]
    return [head] if _NAME.match(head) else []


def _load_last_good(name: str) -> tuple[str, dict] | None:
    if name in _last_good:
        return _last_good[name]
    if not TEAM_GRAPHS_DIR:
        return None
    try:
        with open(os.path.join(TEAM_GRAPHS_DIR, f"{name}.json"), encoding="utf-8") as f:
            saved = json.load(f)
        _last_good[name] = (saved["fetched"], saved["graph"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return _last_good[name]


def _save_last_good(name: str, fetched: str, g: dict) -> None:
    _last_good[name] = (fetched, g)
    if not TEAM_GRAPHS_DIR:
        return
    try:
        os.makedirs(TEAM_GRAPHS_DIR, exist_ok=True)
        tmp = os.path.join(TEAM_GRAPHS_DIR, f".{name}.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"fetched": fetched, "graph": g}, f)
        os.replace(tmp, os.path.join(TEAM_GRAPHS_DIR, f"{name}.json"))
    except OSError as exc:
        log.warning("explorer: could not keep team graph %s on disk: %s", name, exc)


def team_status() -> dict[str, dict]:
    """What the last refresh did with each team graph, for /health."""
    return {name: dict(st) for name, st in _teams.items()}


def team_file_problems() -> list[str]:
    """Lines of TEAM_GRAPHS_FILE the last refresh had to skip, for /health."""
    return list(_team_file_problems)


def _brief(node: dict) -> dict:
    return {"id": node["id"], "name": node["name"], "kind": node["kind"], "summary": node.get("summary", "")}


def _link(g: dict, node: dict) -> dict:
    """Where the operator can see the node: its file in the graph's repo (node_url) and, when
    the Explorer page shows it, the page (explorer_url). The code graph links its YAML only."""
    if g.get("graph") == "code":
        if not CODE_GRAPH_SOURCE_URL:
            return {}
        return {"node_url": f"{CODE_GRAPH_SOURCE_URL}/{node['path']}" if node.get("path") else CODE_GRAPH_SOURCE_URL}
    out = {}
    if EXPLORER_GRAPH_SOURCE_URL and node.get("path"):
        out["node_url"] = f"{EXPLORER_GRAPH_SOURCE_URL.rstrip('/')}/{node['path']}"
    if EXPLORER_PAGE_URL and _on_page(node["id"]):
        out["explorer_url"] = f"{EXPLORER_PAGE_URL}?node={node['id']}"
    return out


def _on_page(nid: str) -> bool:
    """Whether the Explorer page shows the node: always, unless EXPLORER_PAGE_GRAPH_URL names
    the page's own graph, which may hold fewer nodes than the one Sherlock answers from."""
    if not EXPLORER_PAGE_GRAPH_URL:
        return True
    page = _state["page"]["graph"]
    return bool(page) and any(n.get("id") == nid for n in page.get("nodes", []))


def _find(nodes: list[dict], query: str) -> list[dict]:
    q = query.strip().lower()
    by_id = [n for n in nodes if n["id"].lower() == q]
    if by_id:
        return by_id
    exact = [n for n in nodes if q in (n["id"].lower(), n["name"].lower())]
    if exact:
        return exact
    named = [n for n in nodes if q in n["id"].lower() or q in n["name"].lower()]
    if named:
        return named
    return [n for n in nodes if q in n.get("summary", "").lower()]


def describe(g: dict, query: str) -> dict:
    """Look a node up by id or name and return it with its neighbours."""
    nodes = g["nodes"]
    by_id = {n["id"]: n for n in nodes}
    matches = _find(nodes, query) if query.strip() else []
    if len(matches) > 1:
        # several nodes share the exact name: show the partial matches too,
        # so a search like "cert" also finds what refreshes the certificate
        q = query.strip().lower()
        matches += [n for n in nodes if n not in matches and (q in n["id"].lower() or q in n["name"].lower())]

    if len(matches) != 1:
        result = {
            "generated": g.get("generated"),
            "matches": [_brief(n) for n in matches],
        }
        if not matches:
            result["note"] = f"No node matches {query!r}. known_nodes lists every node in this graph."
            result["known_nodes"] = [f"{n['id']} ({n['kind']})" for n in nodes]
        else:
            result["note"] = "Several nodes match. Call again with one exact id."
        return result

    node = matches[0]
    nid = node["id"]

    def label(other_id: str) -> str:
        other = by_id.get(other_id)
        return f"{other_id} ({other['kind']})" if other else other_id

    upstream = [
        {"node": label(e["target"]), "why": e.get("why", "")} for e in node.get("depends_on", [])
    ] + [
        {"node": label(n["id"]), "sends": e.get("what", "")}
        for n in nodes for e in n.get("flows_to", []) if e["target"] == nid
    ]
    downstream = [
        {"node": label(e["target"]), "receives": e.get("what", "")} for e in node.get("flows_to", [])
    ] + [
        {"node": label(n["id"]), "needs_it_for": e.get("why", "")}
        for n in nodes for e in n.get("depends_on", []) if e["target"] == nid
    ]

    placement = []
    parent = node.get("runs_on")
    while parent and parent not in placement:
        placement.append(parent)
        parent = by_id.get(parent, {}).get("runs_on")

    code = g.get("graph") == "code"
    hidden = ("path", "depends_on", "flows_to") + (("review",) if code else ())
    detail = {k: v for k, v in node.items() if k not in hidden}
    detail.update(_link(g, node))
    if g.get("node_teams", {}).get(nid):
        detail["team"] = g["node_teams"][nid]
    if code:
        detail["graph_note"] = ("From the code graph: generated from every production repo's code and "
                                "reviewed edge by edge by an operator. Not shown in the Explorer.")
    detail.update({
        "runs_on_chain": [label(p) for p in placement],
        "runs_here": [label(n["id"]) for n in nodes if n.get("runs_on") == nid],
        "upstream": upstream,
        "downstream": downstream,
        "generated": g.get("generated"),
    })
    return {"node": detail}


def _upstream_edges(g: dict) -> dict[str, list[tuple[str, str, bool]]]:
    """node id → [(upstream id, how it is connected, is a data-flow edge)]."""
    edges: dict[str, list[tuple[str, str, bool]]] = {n["id"]: [] for n in g["nodes"]}
    for n in g["nodes"]:
        for e in n.get("depends_on", []):
            edges[n["id"]].append((e["target"], f"depends on ({e.get('why', '')})", False))
        if n.get("runs_on"):
            edges[n["id"]].append((n["runs_on"], "runs on", False))
        if n.get("part_of") and n["part_of"] in edges:
            edges[n["id"]].append((n["part_of"], "is part of", False))
        for e in n.get("flows_to", []):
            if not e.get("loop") and e["target"] in edges:
                edges[e["target"]].append((n["id"], f"is fed by ({e.get('what', '')})", True))
    return edges


_FLOW_COST = 2
# A working node is evidence only about what it relies on closely: its own
# dependency, host or container, or one step beyond. Further out, almost
# every shared host or database is "relied on" by something healthy.
_HEALTHY_EVIDENCE_COST = 2


def _walk_up(edges: dict, start: str, max_depth: int,
             blocked: frozenset[str] = frozenset()) -> dict[str, tuple[int, list[str]]]:
    """Cheapest walk towards causes: reached node → (cost, path from start as text steps).

    A dependency or host step costs 1. A data-flow step costs _FLOW_COST,
    because missing input is weaker evidence than a broken dependency, and
    flows are followed only along start's own data path: once the walk steps
    onto something start depends on or runs on, what feeds that dependency
    can no longer break start. The walk does not continue past a blocked
    node (one reported working): what a working node relies on cannot be
    why start is broken.
    """
    best: dict[str, tuple[int, list[str]]] = {}
    seen: set[tuple[str, bool]] = set()
    heap = [(0, 0, start, True, [start])]
    while heap:
        cost, hops, cur, on_data_path, path = heapq.heappop(heap)
        if (cur, on_data_path) in seen:
            continue
        seen.add((cur, on_data_path))
        best.setdefault(cur, (cost, path))
        if hops == max_depth or (cur in blocked and cur != start):
            continue
        for up, how, is_flow in edges.get(cur, []):
            if is_flow and not on_data_path:
                continue
            step_cost = _FLOW_COST if is_flow else 1
            heapq.heappush(heap, (cost + step_cost, hops + 1, up, on_data_path and is_flow,
                                  path + [f"{how} → {up}"]))
    return best


def shared_causes(g: dict, symptoms: list[str | list[str]], healthy: list[str] | None = None,
                  max_depth: int = 6, limit: int = 8) -> dict:
    """Rank the upstream nodes that could explain the reported symptoms.

    Each entry in symptoms is one thing the operator reported: a node, or a
    list of nodes the report could mean (an operation and the service it
    runs in, say). A candidate explains a symptom when any of its nodes
    depends on it, runs on it or is fed by it, directly or through other
    nodes, so mapping one report to several nodes never counts it twice.
    Reports whose nodes run on one another (an operation and its service)
    are merged into one. A service stands for the operations that run in
    it, since the explorer records dependencies on operations.
    Candidates that
    explain more symptoms, over shorter paths (a data-flow step counts
    double), and affect fewer other nodes rank first. Nodes reported healthy
    are dropped, and paths do not run through them: if a node works, what it
    relies on cannot explain a symptom through it. A candidate that a healthy
    node also relies on is kept but flagged, and ranks below every candidate
    that explains as many symptoms and no healthy node relies on, however
    close: a working dependant is strong evidence the candidate works.
    """
    nodes = g["nodes"]
    by_id = {n["id"]: n for n in nodes}

    def resolve(names: list[str]) -> tuple[list[str], dict]:
        ids, problems = [], {}
        for name in names:
            found = _find(nodes, name)
            if len(found) == 1:
                ids.append(found[0]["id"])
            else:
                problems[name] = [_brief(n) for n in found] or "no node matches"
        return ids, problems

    operations_on: dict[str, list[str]] = {}
    for n in nodes:
        if n["kind"] == "operation" and n.get("runs_on"):
            operations_on.setdefault(n["runs_on"], []).append(n["id"])

    reports = [[s] if isinstance(s, str) else list(s) for s in symptoms]
    report_ids, unresolved = [], {}
    for names in reports:
        ids, problems = resolve(names)
        ids += [op for i in list(ids) for op in operations_on.get(i, []) if op not in ids]
        report_ids.append(ids)
        unresolved.update(problems)
    healthy_ids, unresolved_healthy = resolve(healthy or [])
    unresolved.update(unresolved_healthy)
    if unresolved:
        return {
            "unresolved": unresolved,
            "note": "Map each of these to one exact node id (or ask the operator), then call again.",
            "known_nodes": [f"{n['id']} ({n['kind']})" for n in nodes],
        }

    def placement(nid: str) -> set[str]:
        chain, cur = set(), nid
        while cur and cur not in chain:
            chain.add(cur)
            cur = by_id.get(cur, {}).get("runs_on")
        return chain

    merged_reports: list[list[str]] = []
    for ids in report_ids:
        home = next((r for r in merged_reports
                     if any(a in placement(b) or b in placement(a) for a in ids for b in r)), None)
        if home is None:
            merged_reports.append(list(ids))
        else:
            home.extend(i for i in ids if i not in home)
    report_ids = merged_reports

    edges = _upstream_edges(g)
    reached: dict[str, dict[str, tuple[int, list[str]]]] = {}
    for ids in report_ids:
        merged: dict[str, tuple[int, list[str]]] = {}
        for sid in ids:
            for nid, (cost, path) in _walk_up(edges, sid, max_depth, frozenset(healthy_ids)).items():
                if nid not in merged or cost < merged[nid][0]:
                    merged[nid] = (cost, path)
        reached[" / ".join(ids)] = merged
    healthy_reach = {h: _walk_up(edges, h, max_depth) for h in healthy_ids}
    downstream_size: dict[str, int] = {}
    for n in nodes:
        for up in _walk_up(edges, n["id"], max_depth):
            if up != n["id"]:
                downstream_size[up] = downstream_size.get(up, 0) + 1

    candidates = []
    for cid in set().union(*reached.values()) - set(healthy_ids):
        explains = {s: p[cid] for s, p in reached.items() if cid in p}
        cand = by_id[cid]
        entry = {
            **_brief(cand),
            "explains": len(explains),
            "paths": {s: " ".join([p[0]] + [f"—{step}" for step in p[1:]]) for s, (_, p) in explains.items()},
            **_link(g, cand),
            "affects_other_nodes": downstream_size.get(cid, 0),
        }
        if g.get("node_teams", {}).get(cid):
            entry["team"] = g["node_teams"][cid]
        if cand.get("runbook"):
            entry["runbook"] = cand["runbook"]
        if cand.get("review"):
            entry["review"] = cand["review"]
        relied_on_by_healthy = [h for h, p in healthy_reach.items() if cid in p and p[cid][0] <= _HEALTHY_EVIDENCE_COST]
        if relied_on_by_healthy:
            entry["also_relied_on_by_healthy"] = relied_on_by_healthy
        entry["_rank"] = (
            -len(explains),
            len(relied_on_by_healthy),
            max(c for c, _ in explains.values()),
            sum(c for c, _ in explains.values()),
            downstream_size.get(cid, 0),
        )
        candidates.append(entry)

    candidates.sort(key=lambda c: (c["_rank"], c["id"]))
    for c in candidates:
        del c["_rank"]
    return {
        "symptoms": list(reached),
        "healthy": healthy_ids,
        "candidates": candidates[:limit],
        "candidates_total": len(candidates),
        "generated": g.get("generated"),
        "note": (
            "Candidates come from the explorer's edges, not from live data. "
            "Treat them as suspects to check, not a diagnosis."
        ),
    }
