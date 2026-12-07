#!/usr/bin/env python3
"""Check a system graph against Sherlock's graph format (formats/graph.md).

    python3 check_graph.py graph.json            # nodes marked for review are drafts, the rest reviewed
    python3 check_graph.py --draft graph.json    # every node a draft: gaps a review fills in are warnings

Prints one line per problem and exits 1 if there are errors. Needs only the
Python standard library, so it runs anywhere the graph is written.
"""

from __future__ import annotations

import json
import re
import sys

KINDS = {"site", "cluster", "host", "service", "operation", "database", "storage", "queue", "web-app", "external"}
FRAMEWORKS = {"docker-swarm", "docker-compose", "kubernetes", "systemd", "cron", "other", "unknown"}
RUNNABLE = {"service", "web-app", "database", "queue"}
# What each kind may run on.
PARENTS = {
    "operation": {"service"},
    "service": {"host", "cluster"},
    "web-app": {"host", "cluster"},
    "database": {"host", "cluster"},
    "queue": {"host", "cluster"},
    "storage": {"host", "cluster", "site"},
    "host": {"cluster", "site"},
    "cluster": {"site"},
    "external": {"host", "cluster", "site"},
}
NODE_FIELDS = {"id", "name", "kind", "summary", "description", "runs_on", "part_of", "repo", "docs",
               "runbook", "logs", "config", "links", "depends_on", "flows_to", "deployment", "review",
               "sources", "path"}
EDGE_FIELDS = {"target", "why", "what", "loop", "sources"}
ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ADDRESS = [
    re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),            # IPv4 address
    re.compile(r"\b[a-z][\w.-]*:\d{2,5}\b", re.I),          # host:port
    re.compile(r"\b(?:tcp|udp|ipc|ws|wss)://\S+", re.I),    # non-web URLs
    re.compile(r"\bports?\s+\d{2,5}", re.I),                # "port 5432"
    re.compile(r"\b(?:tcp|udp)\s*:\s*\d{2,5}\b", re.I),        # "tcp :2375"
    re.compile(r"<address>(?:-\d{2,5})?"),                    # a redacted address left in
]
ADDRESS_ID = re.compile(r"(?:^|-)(?:addr[0-9a-f]{5,}|(?:tcp|udp)-.*-\d{2,5})(?:-|$)")
FILE_LIKE = re.compile(r"\.(?:ya?ml|json|toml|ini|cfg|conf|pkl|p|npy|npz|pt|pem|key|crt|txt|csv|html|py|sh|sqlite3?|db)$"
                       r"|^/(?:etc|dev|proc|sys)/|^/var/run/", re.I)


def _is_url(v) -> bool:
    return isinstance(v, str) and re.match(r"^https?://", v) is not None


def _address(text: str) -> str | None:
    for r in ADDRESS:
        m = r.search(text or "")
        if m:
            return m.group(0)
    return None


def _text_fields(node: dict):
    for f in ("name", "summary", "description", "review"):
        yield f, node.get(f) or ""
    for i, line in enumerate(node.get("logs") or []):
        yield f"logs[{i}]", line
    for i, link in enumerate(node.get("links") or []):
        yield f"links[{i}].label", link.get("label", "") if isinstance(link, dict) else ""
    for i, src in enumerate(node.get("sources") or []):
        yield f"sources[{i}].title", src.get("title", "") if isinstance(src, dict) else ""
    dep = node.get("deployment")
    if isinstance(dep, dict):
        yield "deployment.note", dep.get("note") or ""
    for f in ("depends_on", "flows_to"):
        for i, e in enumerate(node.get(f) or []):
            if isinstance(e, dict):
                for key in ("why", "what"):
                    if key in e:
                        yield f"{f}[{i}].{key}", e[key]
                for j, src in enumerate(e.get("sources") or []):
                    yield f"{f}[{i}].sources[{j}].title", src.get("title", "") if isinstance(src, dict) else ""


def _check_sources(sources, where: str, errors: list[str]) -> None:
    if not isinstance(sources, list):
        errors.append(f"{where}: sources must be a list")
        return
    for i, s in enumerate(sources):
        if not isinstance(s, dict) or not isinstance(s.get("kind"), str) or not s["kind"]:
            errors.append(f"{where}: sources[{i}] needs a kind")
            continue
        if s["kind"] != "manual" and not _is_url(s.get("ref")):
            errors.append(f"{where}: sources[{i}].ref must be an http(s) URL (only a manual source may have none)")
        if "checked" in s and not DATE_RE.match(str(s["checked"])):
            errors.append(f"{where}: sources[{i}].checked must be YYYY-MM-DD")


TEXT_FIELDS = ("name", "kind", "summary", "description", "runs_on", "part_of", "repo", "runbook", "review", "path")
SOURCE_TEXT = ("kind", "ref", "title", "checked")


def _shape(n: dict, nid: str, errors: list[str]) -> dict:
    """A copy of the node with every value of the wrong type reported and left out,
    so the checks after this one only ever see the types they expect."""
    def bad(where: str, want: str) -> None:
        errors.append(f"{nid}: {where} must be {want}")

    def text_list(v, where):
        if not isinstance(v, list):
            return bad(where, "a list of text")
        if not all(isinstance(x, str) for x in v):
            bad(where, "a list of text")
        return [x for x in v if isinstance(x, str)]

    def sources(v, where):
        if not isinstance(v, list):
            return bad(where, "a list of sources")
        out = []
        for i, src in enumerate(v):
            if not isinstance(src, dict):
                bad(f"{where}[{i}]", "an object with kind, ref, title")
                continue
            src = dict(src)
            for k in SOURCE_TEXT:
                if k in src and not isinstance(src[k], str):
                    bad(f"{where}[{i}].{k}", "text")
                    del src[k]
            if "covers" in src and text_list(src["covers"], f"{where}[{i}].covers") is None:
                del src["covers"]
            out.append(src)
        return out

    n = dict(n)
    for f in TEXT_FIELDS:
        if f in n and not isinstance(n[f], str):
            bad(f, "text")
            del n[f]
    for f in ("docs", "config", "logs"):
        if f in n:
            v = text_list(n[f], f)
            n[f] = v if v is not None else []
    if "links" in n and not isinstance(n["links"], list):
        bad("links", "a list of {label, url}")
        n["links"] = []
    if "sources" in n:
        n["sources"] = sources(n["sources"], "sources") or []
    if "deployment" in n:
        if not isinstance(n["deployment"], dict):
            bad("deployment", "an object (framework, name, stack, start, note)")
            del n["deployment"]
        else:
            dep = dict(n["deployment"])
            for k in list(dep):
                if not isinstance(dep[k], str):
                    bad(f"deployment.{k}", "text")
                    del dep[k]
            n["deployment"] = dep
    for f in ("depends_on", "flows_to"):
        if f not in n:
            continue
        if not isinstance(n[f], list):
            bad(f, "a list of edges")
            n[f] = []
            continue
        edges = []
        for i, e in enumerate(n[f]):
            if not isinstance(e, dict):
                bad(f"{f}[{i}]", "an object with a target")
                continue
            e = dict(e)
            if not isinstance(e.get("target"), str):
                bad(f"{f}[{i}].target", "a node id")
                continue
            for k in ("why", "what"):
                if k in e and not isinstance(e[k], str):
                    bad(f"{f}[{i}].{k}", "text")
                    del e[k]
            if "loop" in e and not isinstance(e["loop"], bool):
                bad(f"{f}[{i}].loop", "true or false")
                del e["loop"]
            if "sources" in e:
                e["sources"] = sources(e["sources"], f"{f}[{i}].sources") or []
            edges.append(e)
        n[f] = edges
    return n


def check(graph, draft: bool = False) -> tuple[list[str], list[str]]:
    """(errors, warnings) for a parsed graph."""
    errors: list[str] = []
    warnings: list[str] = []
    # What a review fills in later: warnings on a node marked for review (or in a draft), errors once reviewed.
    gaps_of = lambda n: warnings if draft or n.get("review") else errors

    if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
        return ["the file must be a JSON object with a nodes list"], []
    nodes = [n for n in graph["nodes"] if isinstance(n, dict)]
    if len(nodes) != len(graph["nodes"]):
        errors.append("every entry in nodes must be an object")

    by_id: dict[str, dict] = {}
    for i, n in enumerate(nodes):
        nid = n.get("id")
        if not isinstance(nid, str) or not ID_RE.match(nid):
            errors.append(f"nodes[{i}]: id {nid!r} must be lowercase kebab-case")
            continue
        if nid in by_id:
            errors.append(f"{nid}: id used by more than one node")
        by_id[nid] = _shape(n, nid, errors)

    for nid, n in by_id.items():
        gaps = gaps_of(n)
        kind = n.get("kind")
        for extra in sorted(set(n) - NODE_FIELDS):
            errors.append(f"{nid}: unknown field {extra!r}")
        if not isinstance(n.get("name"), str) or not n["name"].strip():
            errors.append(f"{nid}: name is required")
        if kind not in KINDS:
            errors.append(f"{nid}: kind {kind!r} must be one of {', '.join(sorted(KINDS))}")
        if not isinstance(n.get("summary"), str) or not n["summary"].strip():
            errors.append(f"{nid}: summary is required (one sentence)")

        if kind == "site" and n.get("runs_on"):
            errors.append(f"{nid}: a site doesn't run on anything; remove runs_on")
        elif kind != "site" and not n.get("runs_on"):
            gaps.append(f"{nid}: missing runs_on (everything but a site runs somewhere)")
        if n.get("runs_on") and n["runs_on"] not in by_id:
            errors.append(f"{nid}: runs_on {n['runs_on']!r} is not a node")
        if n.get("part_of") and n["part_of"] not in by_id:
            warnings.append(f"{nid}: part_of {n['part_of']!r} is not a node; Sherlock ignores it")
        parent = by_id.get(n.get("runs_on") or "")
        if parent and kind in PARENTS and parent.get("kind") not in PARENTS[kind]:
            allowed = " or ".join(sorted(PARENTS[kind]))
            gaps.append(f"{nid}: {kind} must run on a {allowed}, but {parent['id']!r} is a {parent.get('kind')}")

        for f in ("depends_on", "flows_to"):
            seen = set()
            for i, e in enumerate(n.get(f) or []):
                t = e.get("target") if isinstance(e, dict) else None
                if t is None:
                    errors.append(f"{nid}: {f}[{i}] needs a target")
                    continue
                if t not in by_id:
                    errors.append(f"{nid}: {f} target {t!r} is not a node")
                if t == nid:
                    errors.append(f"{nid}: {f} points at itself")
                if t in seen:
                    errors.append(f"{nid}: {f} lists {t!r} twice")
                seen.add(t)
                if f == "depends_on" and "loop" in e:
                    errors.append(f"{nid}: loop only applies to flows_to")
                for extra in sorted(set(e) - EDGE_FIELDS):
                    errors.append(f"{nid}: {f}[{i}] has unknown field {extra!r}")
                if "sources" in e:
                    _check_sources(e["sources"], f"{nid}: {f}[{i}]", errors)

        for f in ("repo", "runbook"):
            if f in n and not _is_url(n[f]):
                errors.append(f"{nid}: {f} must be an http(s) URL")
        for f in ("docs", "config"):
            for u in n.get(f) or []:
                if not _is_url(u):
                    errors.append(f"{nid}: {f} entry {u!r} must be an http(s) URL")
        for link in n.get("links") or []:
            if not isinstance(link, dict) or not link.get("label") or not _is_url(link.get("url")):
                errors.append(f"{nid}: each link needs a label and an http(s) url")

        if not n.get("sources"):
            gaps.append(f"{nid}: add at least one entry under sources (where this comes from)")
        _check_sources(n.get("sources") or [], nid, errors)

        dep = n.get("deployment")
        if kind in RUNNABLE:
            if not isinstance(dep, dict):
                errors.append(f"{nid}: a {kind} needs a deployment (framework, name, start); use framework unknown if you don't know")
            else:
                fw = dep.get("framework")
                if fw not in FRAMEWORKS:
                    errors.append(f"{nid}: deployment.framework must be one of {', '.join(sorted(FRAMEWORKS))}")
                elif fw == "unknown":
                    warnings.append(f"{nid}: deployment framework unknown")
                else:
                    if fw != "other" and not dep.get("name"):
                        errors.append(f"{nid}: deployment.name is required for {fw} (the service, deployment or unit name)")
                    if not dep.get("start"):
                        warnings.append(f"{nid}: no start or restart instructions (deployment.start)")
                if "start" in dep and not _is_url(dep["start"]):
                    errors.append(f"{nid}: deployment.start must be an http(s) URL")
        elif dep is not None:
            errors.append(f"{nid}: only services, web apps, databases and queues have a deployment")

        for field, text in _text_fields(n):
            if not isinstance(text, str):
                errors.append(f"{nid}: {field} must be text, not {type(text).__name__}")
                continue
            hit = _address(text)
            if hit:
                errors.append(f"{nid}: {field} contains {hit!r}; leave addresses and ports out and link the config file instead")
        if ADDRESS_ID.search(nid):
            errors.append(f"{nid}: the id is built from an address or port; give it a plain id from what it is")
        if kind == "storage" and isinstance(n.get("name"), str) and FILE_LIKE.search(n["name"].strip()) \
                and not re.search(r"[*{<]|YYYY", n["name"]):
            warnings.append(f"{nid}: looks like a single file or device, not storage (a file system, an area of one, or an object store); "
                            "a config file belongs in its service's config field")
        if n.get("review"):
            warnings.append(f"{nid}: marked for review: {n['review']}")

    # runs_on must form a tree.
    loops = set()
    for nid in by_id:
        path, cur = [], nid
        while cur in by_id:
            if cur in path:
                cycle = path[path.index(cur):] + [cur]
                if frozenset(cycle) not in loops:
                    loops.add(frozenset(cycle))
                    errors.append(f"runs_on loop: {' → '.join(cycle)}")
                break
            path.append(cur)
            cur = by_id[cur].get("runs_on")

    # Data flow should read as a pipeline: report cycles not marked loop.
    flows = {nid: [e["target"] for e in n.get("flows_to") or []
                   if isinstance(e, dict) and not e.get("loop") and e.get("target") in by_id]
             for nid, n in by_id.items()}
    state: dict[str, int] = {}
    reported = set()

    def visit(nid: str, stack: list[str]):
        state[nid] = 1
        stack.append(nid)
        for t in flows[nid]:
            if state.get(t) == 1:
                cycle = stack[stack.index(t):] + [t]
                key = frozenset(cycle)
                if key not in reported:
                    reported.add(key)
                    warnings.append(f"data-flow cycle: {' → '.join(cycle)}; mark the closing edge loop: true if it is real")
            elif t not in state:
                visit(t, stack)
        stack.pop()
        state[nid] = 2

    sys.setrecursionlimit(max(1000, 4 * len(by_id) + 100))
    for nid in by_id:
        if nid not in state:
            visit(nid, [])

    return errors, warnings


def main(argv: list[str]) -> int:
    draft = "--draft" in argv
    paths = [a for a in argv if not a.startswith("--")]
    if len(paths) != 1:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    try:
        with open(paths[0], encoding="utf-8") as f:
            graph = json.load(f)
    except (OSError, ValueError) as exc:
        print(f"error: could not read {paths[0]} as JSON: {exc}", file=sys.stderr)
        return 1
    errors, warnings = check(graph, draft)
    for w in warnings:
        print(f"warning: {w}")
    for e in errors:
        print(f"error: {e}")
    nodes = graph.get("nodes", []) if isinstance(graph, dict) else []
    edges = sum(len(n.get("depends_on") or []) + len(n.get("flows_to") or []) for n in nodes if isinstance(n, dict))
    print(f"{len(nodes)} nodes, {edges} edges: "
          f"{len(errors)} error(s), {len(warnings)} warning(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
