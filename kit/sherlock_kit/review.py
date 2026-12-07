"""Operator review of a generated graph, one item at a time.

Items are edges (or groups of similar edges). The hand-built graph, when given, only sorts the
queue: edges it lacks come first, since that is where the graph grows; edges it agrees with come
last as batches; edges only it has become questions."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import yaml

from sherlock_kit import graph

FILE = "review.json"
DECISIONS = ("accept", "reject", "fix", "unsure")
GROUP_KINDS = {"queue", "storage"}
GROUP_MIN = 3


def _id(edges: list) -> str:
    return hashlib.sha1(json.dumps(sorted(map(list, edges))).encode()).hexdigest()[:10]


def _line(nodes: dict, s: str, f: str, t: str) -> dict:
    e = next((x for x in nodes[s].get(f) or [] if x["target"] == t), {})
    refs = [src["ref"] for src in nodes[s].get("sources") or []
            if src.get("kind") == "code" and f in (src.get("covers") or [f])]
    arrow = "depends on" if f == "depends_on" else "flows to"
    return {"edge": [s, f, t], "text": f"{s} {arrow} {t}", "why": e.get("why") or e.get("what") or "",
            "evidence": refs[:3]}


class Review:
    def __init__(self, graph_dir: Path, key: str | None = None, aliases: Path | None = None, repo: str | None = None):
        self.dir = Path(graph_dir)
        self.repo = repo
        self.path = self.dir / FILE
        self.nodes = graph.load_nodes(self.dir)
        self.key = graph.load_nodes(key) if key else {}
        self.alias = graph.auto_aliases(self.key, self.nodes) if self.key else {}
        if aliases:
            self.alias.update(yaml.safe_load(Path(aliases).read_text()) or {})
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {"decisions": {}}

    def save(self):
        self.path.write_text(json.dumps(self.state, indent=1))

    def _a(self, x: str) -> str:
        return self.alias.get(x, x)

    def _parent(self, nid: str) -> str:
        return self.nodes[nid].get("part_of") or nid

    def items(self) -> list[dict]:
        nodes = self.nodes
        key_pairs = {frozenset((s, t)) for s, _, t in graph.edges(self.key)}
        known, new = [], []
        for s, f, t in sorted(graph.edges(nodes)):
            if t not in nodes or s == t:
                continue
            pair = frozenset((self._a(s), self._a(t)))
            (known if self.key and len(pair) == 2 and pair in key_pairs else new).append((s, f, t))

        groups: dict[tuple, list] = {}
        singles = []
        for e in new:
            s, f, t = e
            via = next((x for x in nodes[s].get(f) or [] if x["target"] == t), {}).get("what", "").startswith("via ")
            kind = "relay" if via else nodes[t].get("kind")
            if kind in GROUP_KINDS | {"relay"}:
                groups.setdefault((self._parent(s), kind), []).append(e)
            else:
                singles.append(e)
        out = []
        cross = lambda e: self._parent(e[0]) != self._parent(e[2])
        for e in sorted(singles, key=lambda e: (not cross(e), e)):
            out.append({"type": "new", "title": _line(nodes, *e)["text"], "edges": [_line(nodes, *e)]})
        for (parent, kind), es in sorted(groups.items()):
            if len(es) < GROUP_MIN:
                out += [{"type": "new", "title": _line(nodes, *e)["text"], "edges": [_line(nodes, *e)]} for e in es]
                continue
            label = {"queue": "queues", "storage": "storage and paths", "relay": "hand-offs through routers"}[kind]
            out.append({"type": "new-group", "title": f"{parent}: {len(es)} {label}", "edges": [_line(nodes, *e) for e in es]})

        if self.key:
            covered = {self._a(n) for n in nodes}
            inv: dict[str, list] = {}
            for p in nodes:
                inv.setdefault(self._a(p), []).append(p)
            pred_pairs = {frozenset((self._a(s), self._a(t))) for s, _, t in graph.edges(graph.through(nodes, {"queue"}))}
            for s, f, t in sorted(graph.edges(self.key)):
                if s in covered and t in covered and s != t and frozenset((s, t)) not in pred_pairs:
                    out.append({"type": "explorer-only", "title": f"Explorer: {s} {f.replace('_', ' ')} {t}; the kit has no such link",
                                "edges": [{"edge": [s, f, t], "text": f"{s} {f} {t}",
                                           "why": next((x.get("why") or x.get("what") or "" for x in self.key[s].get(f) or [] if x["target"] == t), ""),
                                           "kit_nodes": {s: inv.get(s, []), t: inv.get(t, [])}}]})
            by_parent: dict[str, list] = {}
            for e in known:
                by_parent.setdefault(self._parent(e[0]), []).append(e)
            for parent, es in sorted(by_parent.items()):
                out.append({"type": "agrees", "title": f"{parent}: {len(es)} edges the Explorer also has",
                            "edges": [_line(nodes, *e) for e in es]})
        for it in out:
            it["id"] = _id([e["edge"] for e in it["edges"]])
        if self.repo:
            out = [it for it in out if any(self._from_repo(e) for e in it["edges"])]
        return out

    def _from_repo(self, e: dict) -> bool:
        """Whether an item edge starts at a node from the chosen repo (for Explorer-only edges,
        at a kit node aliased to the Explorer's source)."""
        src = e["edge"][0]
        kit = e.get("kit_nodes", {}).get(src, [src])
        return any((self.nodes.get(n, {}).get("repo") or "").rstrip("/").endswith("/" + self.repo) for n in kit)

    def pending(self) -> list[dict]:
        return [i for i in self.items() if i["id"] not in self.state["decisions"]]

    def next(self) -> dict:
        items = self.items()
        todo = [i for i in items if i["id"] not in self.state["decisions"]]
        if not todo:
            return {"type": "done", "reviewed": len(items)}
        it = todo[0]
        return {**it, "position": len(items) - len(todo) + 1, "of": len(items),
                "instructions": "Show the operator this item; record accept, reject, fix (with a note saying what is right) or unsure."}

    def decide(self, item_id: str, decision: str, note: str | None = None, by: str = "operator") -> dict:
        if decision not in DECISIONS:
            return {"ok": False, "error": f"decision must be one of {', '.join(DECISIONS)}"}
        it = next((i for i in self.items() if i["id"] == item_id), None)
        if it is None:
            return {"ok": False, "error": f"no item {item_id} in this graph"}
        if decision == "fix" and not note:
            return {"ok": False, "error": "a fix needs a note saying what is right"}
        self.state["decisions"][item_id] = {"decision": decision, "note": note, "by": by, "type": it["type"], "title": it["title"],
                                            "edges": [e["edge"] for e in it["edges"]], "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        self.save()
        return {"ok": True, "next": self.next()}

    def fact(self, about: str, note: str, by: str = "operator") -> dict:
        """Something the operator knows that the code cannot show (what an external is, that a
        socket is obsolete, that the Explorer is missing a link); kept for applying to the graph."""
        self.state.setdefault("facts", []).append({"about": about, "note": note, "by": by, "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
        self.save()
        return {"ok": True, "facts": len(self.state["facts"])}

    def status(self) -> dict:
        items = self.items()
        d = self.state["decisions"]
        by = lambda typ: [d[i["id"]]["decision"] for i in items if i["type"] == typ and i["id"] in d]
        out = {"items": len(items), "decided": sum(i["id"] in d for i in items), "by_type": {}}
        for typ in ("new", "new-group", "explorer-only", "agrees"):
            n = sum(i["type"] == typ for i in items)
            if n:
                got = by(typ)
                out["by_type"][typ] = {"items": n, **{k: got.count(k) for k in DECISIONS if got.count(k)}}
        new_edges = [e for i in items if i["type"] in ("new", "new-group") and d.get(i["id"], {}).get("decision") == "accept"
                     for e in i["edges"]]
        out["new_edges_accepted"] = len(new_edges)
        out["facts"] = len(self.state.get("facts", []))
        out["decided_by"] = {}
        for i in items:
            if i["id"] in d:
                who = d[i["id"]].get("by", "operator")
                out["decided_by"][who] = out["decided_by"].get(who, 0) + 1
        return out
