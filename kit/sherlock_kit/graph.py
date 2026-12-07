"""Read and score graphs in the System Explorer format (systems/nodes/<kind>/<id>.yaml)."""

from __future__ import annotations

import json
import re
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import yaml

EDGE_FIELDS = ("depends_on", "flows_to")


def load_nodes(source: str | Path) -> dict[str, dict]:
    s = str(source)
    if s.startswith("http"):
        with urllib.request.urlopen(s, timeout=30) as r:
            nodes = json.load(r)["nodes"]
    elif s.endswith(".json"):
        nodes = json.loads(Path(s).read_text())["nodes"]
    else:
        root = Path(s)
        root = root / "systems" / "nodes" if (root / "systems" / "nodes").is_dir() else root
        nodes = [yaml.safe_load(p.read_text()) for p in sorted(root.rglob("*.yaml"))]
    return {n["id"]: n for n in nodes if n}


def edges(nodes: dict[str, dict]) -> set[tuple[str, str, str]]:
    out = set()
    for nid, n in nodes.items():
        for f in EDGE_FIELDS:
            for e in n.get(f) or []:
                out.add((nid, f, e["target"]))
    return out


def slice_ids(nodes: dict[str, dict], term: str) -> set[str]:
    """Nodes whose id contains `term`, plus what runs on or is part of them."""
    terms = [t.strip().lower() for t in term.split(",") if t.strip()]
    ids = {nid for nid in nodes if any(t in nid.lower() for t in terms)}
    return ids | {nid for nid, n in nodes.items() if n.get("runs_on") in ids or n.get("part_of") in ids}


def through(nodes: dict[str, dict], kinds: set[str]) -> dict[str, dict]:
    """Add writer -> reader flows across nodes of `kinds` (e.g. queues), the way a hand-drawn
    graph often draws a stager straight to its worker."""
    out = {k: {**v, "flows_to": list(v.get("flows_to") or [])} for k, v in nodes.items()}
    for qid, q in nodes.items():
        if q.get("kind") not in kinds:
            continue
        writers = [n for n, v in nodes.items() if any(e["target"] == qid for e in v.get("flows_to") or [])]
        readers = [n for n, v in nodes.items() if any(e["target"] == qid for e in v.get("depends_on") or [])]
        for w in writers:
            for r in readers:
                if w != r:
                    out[w]["flows_to"].append({"target": r, "what": f"via {qid}"})
    return out


@dataclass
class Score:
    key_edges: int
    predicted_edges: int
    matched: list[tuple[str, str]] = field(default_factory=list)
    missed: list[tuple[str, str, str]] = field(default_factory=list)
    extra: list[tuple[str, str, str]] = field(default_factory=list)
    placement: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)

    @property
    def recall(self) -> float:
        return len(self.matched) / self.key_edges if self.key_edges else 0.0

    @property
    def precision(self) -> float:
        return len(self.matched) / self.predicted_edges if self.predicted_edges else 0.0

    def report(self) -> str:
        lines = [
            f"edges: recall {self.recall:.0%} ({len(self.matched)}/{self.key_edges}), "
            f"precision {self.precision:.0%} ({len(self.matched)}/{self.predicted_edges})",
        ]
        placed = sum(1 for k, p in self.placement.values() if k and k == p)
        lines.append(f"placement: {placed}/{len(self.placement)} services on the same runs_on")
        if self.missed:
            lines.append("missed (in the key, not predicted):")
            lines += [f"  {a} --{f}--> {b}" for a, f, b in sorted(self.missed)]
        if self.extra:
            lines.append("extra (predicted, not in the key):")
            lines += [f"  {a} --{f}--> {b}" for a, f, b in sorted(self.extra)]
        wrong = {s: v for s, v in self.placement.items() if v[0] != v[1]}
        if wrong:
            lines.append("placement differs (key vs predicted):")
            lines += [f"  {s}: {k} vs {p}" for s, (k, p) in sorted(wrong.items())]
        return "\n".join(lines)


def score(key: dict[str, dict], predicted: dict[str, dict], scope: set[str],
          aliases: dict[str, str] | None = None) -> Score:
    """Edges touching `scope`, compared ignoring direction and edge type: the kit and the
    hand-built graph often disagree on whether a link is a dependency or a flow."""
    aliases = aliases or {}
    a = lambda x: aliases.get(x, x)
    pred_nodes = {a(k): v for k, v in predicted.items()}
    key_e = {e for e in edges(key) if e[0] in scope or e[2] in scope}
    pred_e = {(a(s), f, a(t)) for s, f, t in edges(predicted)}
    pred_e = {e for e in pred_e if e[0] in scope or e[2] in scope}
    pair = lambda e: frozenset((e[0], e[2]))
    pred_pairs = {pair(e) for e in pred_e}
    key_pairs = {pair(e) for e in key_e}
    matched = sorted({tuple(sorted(p)) for p in key_pairs & pred_pairs})
    placement = {
        nid: (key[nid].get("runs_on"), a(pred_nodes[nid]["runs_on"]) if pred_nodes[nid].get("runs_on") else None)
        for nid in scope
        if nid in pred_nodes and key[nid].get("kind") in ("service", "web-app", "database", "queue")
    }
    return Score(
        key_edges=len(key_pairs),
        predicted_edges=len(pred_pairs),
        matched=matched,
        missed=[e for e in key_e if pair(e) not in pred_pairs],
        extra=[e for e in pred_e if pair(e) not in key_pairs],
        placement=placement,
    )


# ---- automatic matching (frozen rules; no hand-written aliases) ----------------------------

_STOP = {"the", "and", "of", "for", "to", "a", "data", "service", "server", "daemon", "daemons", "queue",
         "volume", "ext", "path"}
_GROUPS = {"service": "unit", "operation": "unit", "web-app": "unit", "database": "store", "storage": "store",
           "queue": "queue", "external": "unit", "host": "place", "cluster": "place", "site": "place"}


def _stem(w: str) -> str:
    for suf in ("ation", "ions", "ion", "ing", "ors", "or", "ers", "er", "ed", "es", "e", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)]
    return w


def _dep_name(n: dict) -> str | None:
    d = n.get("deployment") or {}
    name = d.get("name")
    if not name or "<" in name:
        return None
    return re.sub(r"[^a-z0-9]+", "-", name.lower().split("_", 1)[-1] if d.get("stack") and name.startswith(str(d.get("stack")).split("/")[-1] + "_") else name.lower()).strip("-")


def tokens(n: dict, prefix: str = "", common: set[str] = frozenset()) -> set[str]:
    words = re.split(r"[^a-z0-9]+", f"{n['id']} {n.get('name', '')}".lower())
    return {s for w in words if w and w not in _STOP and w != prefix and not w.isdigit()
            for s in [_stem(w)] if s not in common}


def common_words(nodes, share: float = 0.25, min_nodes: int = 8) -> set[str]:
    """Words in at least `share` of the nodes' names, such as the site's or the org's name on
    every service: they say nothing about which node is which. None in a graph too small to tell."""
    nodes = list(nodes)
    if len(nodes) < min_nodes:
        return set()
    df: dict[str, int] = {}
    for n in nodes:
        for w in tokens(n):
            df[w] = df.get(w, 0) + 1
    return {w for w, c in df.items() if c >= share * len(nodes)}


def auto_aliases(key: dict[str, dict], pred: dict[str, dict], prefix: str = "", threshold: float = 0.5) -> dict[str, str]:
    """Map generated ids to key ids by token overlap within compatible kinds, one to one, best first.
    Unmatched queues fall back to whatever their host (`part_of`) matched."""
    out = {p: p for p in pred if p in key}
    common = common_words(key.values()) | common_words(pred.values())
    dep = lambda n: _dep_name(n)
    by_dep = {dep(kn): k for k, kn in key.items() if dep(kn)}
    for p, pn in pred.items():
        if p not in out and dep(pn) in by_dep and by_dep[dep(pn)] not in out.values():
            out[p] = by_dep[dep(pn)]
    cands = []
    for p, pn in pred.items():
        if p in out:
            continue
        tp = tokens(pn, prefix, common)
        for k, kn in key.items():
            if _GROUPS.get(pn.get("kind")) != _GROUPS.get(kn.get("kind")) or k in out.values():
                continue
            tk = tokens(kn, prefix, common)
            if tp and tk:
                j = len(tp & tk) / len(tp | tk)
                if j >= threshold:
                    cands.append((j, p, k))
    used = set(out.values())
    for j, p, k in sorted(cands, reverse=True):
        if p not in out and k not in used:
            out[p] = k
            used.add(k)
    for p, pn in pred.items():
        if p not in out and pn.get("kind") == "queue" and pn.get("part_of"):
            host = pn["part_of"]
            th = tokens({"id": host}, prefix, common)
            scored = sorted(((len(th & tokens(kn, prefix, common)) / len(th | tokens(kn, prefix, common)), k) for k, kn in key.items()
                             if _GROUPS.get(kn.get("kind")) in ("unit", "queue") and th & tokens(kn, prefix, common)), reverse=True)
            host_m = out.get(host) or (scored[0][1] if scored and scored[0][0] >= 0.5 else None)
            if host_m:
                out[p] = host_m
    return {p: k for p, k in out.items() if p != k}


def strict_matches(key: dict[str, dict], pred: dict[str, dict], scope: set[str], aliases: dict[str, str]) -> tuple[int, int, int]:
    """(matched, key edges, predicted edges) requiring the same direction and edge type."""
    a = lambda x: aliases.get(x, x)
    key_e = {e for e in edges(key) if e[0] in scope or e[2] in scope}
    pred_e = {(a(s), f, a(t)) for s, f, t in edges(pred)}
    pred_e = {e for e in pred_e if (e[0] in scope or e[2] in scope) and e[0] != e[2]}
    return len(key_e & pred_e), len(key_e), len(pred_e)
