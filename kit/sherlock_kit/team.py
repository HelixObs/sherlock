"""Exporting a study into a team's graph repo (one made from the team-graph template).

The repo is one graph that people and the kit both write. A node the kit wrote keeps the kit's
review note until a person reviews it; until then the kit may rewrite or remove it. Once a person
has edited it, the kit never changes what is there: it only adds edges and fields the node lacks,
and says so in a review note.

What the team decided about the kit's output lives in `sherlock-kit.yaml` at the repo's root, so
a rerun keeps it:

    same:            # the kit's id -> the team's (or the site's) id for the same thing
      archiver-svc: archiver
    different:       # pairs the kit suggested as the same thing that are not
      - [queue-jobs, job-runner]
    drop_node: [path-tmp]                      # the kit's ids, or the team's after `same`
    drop_edge:
      - {node: archiver, field: depends_on, target: path-tmp}
    no_link:         # runbook or restart links someone looked for: none of the candidates fit
      - {node: archiver, field: runbook}
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from sherlock_kit import graph, links

CONFIG = "sherlock-kit.yaml"
ADDS = "sherlock-kit adds "
EDGE_FIELDS = ("depends_on", "flows_to")
# Fields the kit fills on a person's node only when the node has none.
FILLABLE = ("runs_on", "part_of", "repo", "deployment")
DEPLOYED_KINDS = ("service", "web-app", "database", "queue")


def is_team_repo(path: Path) -> bool:
    return (Path(path) / "graph.config.json").is_file()


def _dump(doc: dict) -> str:
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def _load_nodes(repo: Path) -> dict[str, tuple[Path, dict]]:
    out = {}
    for p in sorted((repo / "systems" / "nodes").glob("*/*.yaml")):
        doc = yaml.safe_load(p.read_text()) or {}
        if isinstance(doc, dict) and isinstance(doc.get("id"), str):
            out[doc["id"]] = (p, doc)
    return out


def _reviews(doc: dict) -> list[str]:
    r = doc.get("review")
    if isinstance(r, list):
        r = "\n\n".join(x for x in r if isinstance(x, str))
    return [x for x in r.split("\n\n") if x.strip()] if isinstance(r, str) else []


def _set_reviews(doc: dict, notes: list[str]) -> None:
    doc.pop("review", None)
    if notes:
        doc["review"] = "\n\n".join(notes)


_KEEP = ": keep what is right"


def _prune_adds(notes: list[str], doc: dict, same: dict[str, str] | None = None) -> list[str]:
    """The kit's "adds ..." notes, listing only what the node still has: an edge or field a
    person removed, or one dropped since, is not reported as added any more, and a note left
    with nothing is dropped. An edge whose target `same` renamed is listed by its new id.
    Other notes are kept as they are."""
    same = same or {}
    out = []
    for note in notes:
        if not note.startswith(ADDS):
            out.append(note)
        elif note.startswith(ADDS + "runbook ("):
            if doc.get("runbook"):
                out.append(note)
        elif _KEEP in note:
            items, tail = note[len(ADDS):].split(_KEEP, 1)
            kept = []
            for item in items.split(", "):
                field, _, target = item.partition(" ")
                if field in EDGE_FIELDS:
                    target = same.get(target, target)
                    if any(isinstance(e, dict) and e.get("target") == target for e in doc.get(field) or []):
                        if f"{field} {target}" not in kept:
                            kept.append(f"{field} {target}")
                elif doc.get(field):
                    kept.append(item)
            if kept:
                out.append(ADDS + ", ".join(kept) + _KEEP + tail)
        else:
            out.append(note)
    return out


def _rename(nodes: dict[str, dict], same: dict[str, str]) -> dict[str, dict]:
    """Apply `same` to the kit's nodes: ids, edge targets, runs_on and part_of. Two kit nodes
    mapped to one id become one node."""
    out: dict[str, dict] = {}
    for nid, n in nodes.items():
        n = json.loads(json.dumps(n))
        new = same.get(nid, nid)
        n["id"] = new
        _follow(n, same)
        if new in out:
            have = out[new]
            for f in EDGE_FIELDS:
                for e in n.get(f, []):
                    if not any(x["target"] == e["target"] for x in have.setdefault(f, [])):
                        have[f].append(e)
            have["sources"] = have.get("sources", []) + [s for s in n.get("sources", []) if s not in have.get("sources", [])]
        else:
            out[new] = n
    return out


def _follow(n: dict, same: dict[str, str], gone: set[str] = frozenset()) -> bool:
    """Point a node's edges, runs_on and part_of at the ids `same` maps to, dropping those to
    itself, to nodes in `gone`, and repeats. True if anything changed."""
    before = json.dumps(n, sort_keys=True)
    for k in ("runs_on", "part_of"):
        if n.get(k) in same:
            n[k] = same[n[k]]
        if k in n and (n[k] == n.get("id") or n[k] in gone):
            del n[k]
    for f in EDGE_FIELDS:
        if not isinstance(n.get(f), list):
            continue
        kept, seen = [], set()
        for e in n[f]:
            if isinstance(e, dict) and isinstance(e.get("target"), str):
                e["target"] = same.get(e["target"], e["target"])
                if e["target"] == n.get("id") or e["target"] in gone or e["target"] in seen:
                    continue
                seen.add(e["target"])
            kept.append(e)
        n[f] = kept
    return json.dumps(n, sort_keys=True) != before


def _drop(nodes: dict[str, dict], cfg: dict) -> None:
    gone = set(cfg.get("drop_node") or [])
    for nid in gone:
        nodes.pop(nid, None)
    drops = {(d.get("node"), d.get("field"), d.get("target")) for d in cfg.get("drop_edge") or [] if isinstance(d, dict)}
    for n in nodes.values():
        for f in EDGE_FIELDS:
            n[f] = [e for e in n.get(f, []) if e["target"] not in gone and (n["id"], f, e["target"]) not in drops]
        for k in ("runs_on", "part_of"):
            if n.get(k) in gone:
                del n[k]


def _additions(kit: dict, mine: dict) -> tuple[dict, list[str]]:
    """The person's node with what the kit found that it lacks, and what was added."""
    doc = json.loads(json.dumps(mine))
    added = []
    for f in EDGE_FIELDS:
        for e in kit.get(f, []):
            if not any(isinstance(x, dict) and x.get("target") == e["target"] for x in doc.get(f) or []):
                doc.setdefault(f, []).append(e)
                added.append(f"{f} {e['target']}")
    for k in FILLABLE:
        if k == "deployment" and ((kit.get(k) or {}).get("framework") == "unknown" or doc.get("kind") not in DEPLOYED_KINDS):
            continue
        if kit.get(k) and not doc.get(k):
            doc[k] = kit[k]
            added.append(k)
    if added:
        kit_sources = [s for s in kit.get("sources", []) if s not in (doc.get("sources") or [])]
        doc["sources"] = (doc.get("sources") or []) + kit_sources
    return doc, added


def export_into(study, repo: Path, cards_url: str | None = None, kb: str | None = None) -> dict:
    """Write the study's nodes and cards into a team graph repo. Returns what changed, the kit
    nodes that may be a node the team or the site already has, and candidate runbook and start
    links for nodes without them, all for a person to confirm."""
    from sherlock_kit.engine import _github_folder_url

    repo = Path(repo)
    cfg_path = repo / CONFIG
    cfg = yaml.safe_load(cfg_path.read_text()) or {} if cfg_path.exists() else {}
    same = {str(k): str(v) for k, v in (cfg.get("same") or {}).items()}
    cards_url = cards_url or _github_folder_url(repo) or ""
    review = study.REVIEW

    kit_raw = study.node_docs(cards_url)
    old = getattr(study, "renamed", {})  # ids the kit used to give, still accepted in sherlock-kit.yaml
    if old:
        same = {old.get(k, k): v for k, v in same.items()}
        cfg = {**cfg, "different": [[old.get(x[0], x[0]), x[1]] for x in cfg.get("different") or [] if isinstance(x, list) and len(x) == 2],
               "drop_node": [old.get(x, x) for x in cfg.get("drop_node") or []],
               "drop_edge": [{**d, "node": old.get(d.get("node"), d.get("node")), "target": old.get(d.get("target"), d.get("target"))}
                             for d in cfg.get("drop_edge") or [] if isinstance(d, dict)],
               "no_link": [{**d, "node": old.get(d.get("node"), d.get("node"))} for d in cfg.get("no_link") or [] if isinstance(d, dict)]}
    cfg = {**cfg, "drop_edge": [{**d, "node": same.get(d.get("node"), d.get("node")), "target": same.get(d.get("target"), d.get("target"))}
                                for d in cfg.get("drop_edge") or [] if isinstance(d, dict)]}
    kit = _rename(kit_raw, same)
    _drop(kit, cfg)
    gcfg = json.loads((repo / "graph.config.json").read_text()) if (repo / "graph.config.json").exists() else {}
    runbook_base = gcfg.get("runbook_base") or ""
    folders = links.runbook_folders(runbook_base) if runbook_base else {}
    for n in kit.values():
        if not n.get("runbook") and (url := links.runbook_for(n, folders)):
            n["runbook"] = url
    existing = _load_nodes(repo)
    report_runbooks: list[str] = []
    for nid, (path, doc) in existing.items():
        if _reviews(doc) == [review]:
            continue
        changed = _follow(doc, same, set(cfg.get("drop_node") or []))
        pruned = _prune_adds(_reviews(doc), doc, same)
        if pruned != _reviews(doc):
            _set_reviews(doc, pruned)
            changed = True
        if not doc.get("runbook") and (url := links.runbook_for(doc, folders)):
            doc["runbook"] = url
            _set_reviews(doc, _reviews(doc) + [ADDS + "runbook (the folder named after it under runbook_base in graph.config.json): "
                                                      "keep it if it is the right runbook."])
            report_runbooks.append(nid)
            changed = True
        if changed:
            path.write_text(_dump(doc))
    site_path = repo / ".cache" / "site-graph.json"
    site = {n["id"]: n for n in (json.loads(site_path.read_text()).get("nodes", []) if site_path.exists() else [])
            if isinstance(n, dict) and isinstance(n.get("id"), str)}

    report = {"added": [], "rewritten": [], "added_to": {}, "removed": [], "shared": [], "suggest_same": [], "suggest_links": []}
    nodes_dir = repo / "systems" / "nodes"
    unchecked: list[str] = []
    for nid, n in kit.items():
        if nid in site and nid not in existing:
            report["shared"].append(nid)  # the site graph has it; the team's nodes point at it by id
            continue
        if nid not in existing:
            p = nodes_dir / n["kind"] / f"{nid}.yaml"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(_dump(n))
            report["added"].append(nid)
            continue
        path, mine = existing[nid]
        notes = _reviews(mine)
        if notes == [review]:  # still the kit's: rewrite it
            unchecked.append(nid)
            if mine != n:
                path.unlink()
                p = nodes_dir / n["kind"] / f"{nid}.yaml"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(_dump(n))
                report["rewritten"].append(nid)
            continue
        base = {**mine}
        earlier = [x for x in notes if x.startswith(ADDS)]
        _set_reviews(base, [x for x in notes if not x.startswith(ADDS)])
        doc, added = _additions(n, base)
        earlier = _prune_adds(earlier, doc, same)
        if added:
            earlier.append(ADDS + ", ".join(added) + ": keep what is right, and record what is "
                           f"not under drop_edge in {CONFIG} so a rerun leaves it out.")
            report["added_to"][nid] = added
        _set_reviews(doc, _reviews(base) + earlier)
        if doc != mine:
            path.write_text(_dump(doc))
    for nid, (path, mine) in existing.items():
        if nid not in kit and _reviews(mine) == [review]:
            path.unlink()
            report["removed"].append(nid)

    for rel, card in study.card_docs().items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_dump(card))

    # Kit nodes that may be one the team or the site already has under another id.
    theirs = {nid: doc for nid, (_, doc) in existing.items() if _reviews(doc) != [review]}
    theirs.update({nid: n for nid, n in site.items() if nid not in theirs})
    different = {tuple(x) for x in cfg.get("different") or [] if isinstance(x, list) and len(x) == 2}
    different |= {(same.get(a, a), same.get(b, b)) for a, b in different}
    new = {nid: kit[nid] for nid in report["added"] + unchecked}
    for k, t in graph.auto_aliases(theirs, new).items():
        if k in new and t in theirs and (k, t) not in different:
            report["suggest_same"].append({"kit": k, "theirs": t, "kit_name": new[k].get("name"), "their_name": theirs[t].get("name"),
                                           "question": f"Is the kit's {k} ({new[k].get('kind')}) the same thing as "
                                                       f"{t} ({theirs[t].get('kind')})? If so, add `{k}: {t}` under same in "
                                                       f"{CONFIG}; if not, add [{k}, {t}] under different. Then export again."})
    org = study.s["org"]
    repos = {r: (Path(v["path"]), f"https://github.com/{org}/{r}", v["role"]) for r, v in study.s["repos"].items()}
    final = {nid: doc for nid, (_, doc) in _load_nodes(repo).items()}
    looked = {(same.get(d.get("node"), d.get("node")), d.get("field")) for d in cfg.get("no_link") or [] if isinstance(d, dict)}
    report["suggest_links"] = [s for s in links.suggest(final, links.kb_path(repo, kb), repos, runbook_base)
                               if (s["node"], s["field"]) not in looked]
    report["runbooks_from_base"] = report_runbooks
    return report
