"""sherlock-kit: study an instrument's repositories into a reviewed system graph."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from sherlock_kit import graph, team, triage
from sherlock_kit.engine import Study


def _workdir(a) -> Path:
    return Path(a.workdir or os.environ.get("SHERLOCK_KIT_WORKDIR") or ".").resolve()


def cmd_triage(a):
    t = triage.triage(a.org)
    out = Path(a.out or _workdir(a) / ".sherlock-kit" / "triage.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(t, indent=1))
    print(triage.summary(t))
    print(f"\nwritten to {out}")


def cmd_init(a):
    wd = _workdir(a)
    tpath = Path(a.triage) if a.triage else wd / ".sherlock-kit" / "triage.json"
    t = json.loads(tpath.read_text()) if tpath.exists() else None
    st = Study(wd)
    st.init(a.org, a.subsystem, a.repos.split(","), a.libraries.split(",") if a.libraries else [],
            a.into, Path(a.checkouts or wd / ".sherlock-kit" / "repos"), t,
            a.deploy_repos.split(",") if a.deploy_repos else [],
            a.search_exclude.split(",") if a.search_exclude else [],
            a.library_cards_from.split(",") if a.library_cards_from else [])
    print(json.dumps(st.status(), indent=1))


def cmd_next(a):
    print(json.dumps(Study(_workdir(a)).next_task(), indent=1))


def cmd_submit(a):
    payload = json.load(sys.stdin if a.file == "-" else open(a.file))
    print(json.dumps(Study(_workdir(a)).submit(a.task_id, payload), indent=1))


def cmd_answer(a):
    print(json.dumps(Study(_workdir(a)).answer(a.question_id, a.text), indent=1))


def cmd_status(a):
    print(json.dumps(Study(_workdir(a)).status(), indent=1))


def cmd_export(a):
    st = Study(_workdir(a))
    into = Path(a.into or st.s.get("into") or _workdir(a) / "graph")
    if team.is_team_repo(into):
        print(json.dumps(team.export_into(st, into, a.cards_url, a.kb), indent=1))
        return
    files = st.export(into, a.cards_url)
    print(f"wrote {len(files)} files under {into}")


def cmd_score(a):
    import yaml
    key = graph.load_nodes(a.key)
    pred = graph.load_nodes(a.pred)
    if a.through:
        pred = graph.through(pred, set(a.through.split(",")))
    scope = graph.slice_ids(key, a.slice)
    if a.aliases:
        aliases = yaml.safe_load(Path(a.aliases).read_text())
        how = f"hand-written aliases from {a.aliases}"
    else:
        aliases = graph.auto_aliases(key, pred, a.slice.split(",")[0].lower())
        how = "automatic matching"
    print(f"scope: {len(scope)} key nodes whose id contains {a.slice!r}; ids matched by {how}")
    m, k, p = graph.strict_matches(key, pred, scope, aliases)
    print(f"strict (same direction and type): recall {m / k:.0%} ({m}/{k}), precision {m / p if p else 0:.0%} ({m}/{p})")
    print("lenient (any link between the same two nodes):")
    print(graph.score(key, pred, scope, aliases).report())
    if a.show_aliases:
        print("aliases:")
        print("\n".join(f"  {x} -> {y}" for x, y in sorted(aliases.items())))


def cmd_join(a):
    import yaml
    from sherlock_kit.engine import Joined
    merges = yaml.safe_load(Path(a.merges).read_text()) or {} if a.merges else {}
    edits = yaml.safe_load(Path(a.edits).read_text()) or {} if a.edits else {}
    j = Joined([Path(x) for x in a.studies], merges, edits)
    if team.is_team_repo(Path(a.into)):
        print(json.dumps(team.export_into(j, Path(a.into), a.cards_url, a.kb), indent=1))
        return
    files = j.export(Path(a.into), a.cards_url)
    nodes = j.link()
    ov = j.overlaps()
    Path(a.into, "overlaps.json").write_text(json.dumps(ov, indent=1))
    print(f"{len(ov)} possible overlaps for the user in {Path(a.into, 'overlaps.json')}; record answers as from: to in a merges file")
    cross = sum(1 for n in nodes.values() for f in ("depends_on", "flows_to") for e in n.get(f, [])
                if n.get("repo") and nodes.get(e["target"], {}).get("repo") and nodes[e["target"]]["repo"] != n["repo"])
    print(f"joined {len(a.studies)} studies: {len(nodes)} nodes, {cross} edges between repos; wrote {len(files)} files under {a.into}")


def cmd_retire(a):
    print(json.dumps(Study(_workdir(a)).retire(a.unit, a.note), indent=1))


def cmd_review(a):
    from sherlock_kit.review import Review
    r = Review(Path(a.graph), a.key, Path(a.aliases) if a.aliases else None, a.repo)
    if a.action == "next":
        out = r.next()
    elif a.action == "fact":
        out = r.fact(a.item, a.note, a.by)
    elif a.action == "pending":
        out = r.pending()
    elif a.action == "decide":
        out = r.decide(a.item, a.decision, a.note, a.by)
    else:
        out = r.status()
    print(json.dumps(out, indent=1))


def cmd_mcp(a):
    from sherlock_kit.mcp_server import main
    main(_workdir(a))


def main(argv=None):
    p = argparse.ArgumentParser(prog="sherlock-kit", description=__doc__)
    p.add_argument("--workdir", help="study folder (default: $SHERLOCK_KIT_WORKDIR or the current folder)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("triage", help="sort an org's repos (GitHub API only, no LLM)")
    s.add_argument("org")
    s.add_argument("--out")
    s.set_defaults(fn=cmd_triage)

    s = sub.add_parser("init", help="start studying a subsystem")
    s.add_argument("--org", required=True)
    s.add_argument("--subsystem", required=True)
    s.add_argument("--repos", required=True, help="comma-separated repos that make up the subsystem")
    s.add_argument("--libraries", help="comma-separated in-house libraries (default: from triage)")
    s.add_argument("--into", help="repo folder the graph is written to")
    s.add_argument("--library-cards-from", help="comma-separated study folders whose library cards to reuse (same commit only)")
    s.add_argument("--search-exclude", help="comma-separated repos org-wide search must skip (e.g. a hand-built graph under test)")
    s.add_argument("--deploy-repos", help="comma-separated repos that deploy the subsystem (stacks, inventories)")
    s.add_argument("--checkouts", help="where to clone (default .sherlock-kit/repos)")
    s.add_argument("--triage")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("next", help="print the next task as JSON")
    s.set_defaults(fn=cmd_next)

    s = sub.add_parser("submit", help="submit a task's result (JSON file, or - for stdin)")
    s.add_argument("task_id")
    s.add_argument("file")
    s.set_defaults(fn=cmd_submit)

    s = sub.add_parser("answer", help="record the user's answer to a question")
    s.add_argument("question_id", help="number or question:<n>")
    s.add_argument("text")
    s.set_defaults(fn=cmd_answer)

    s = sub.add_parser("status")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("export", help="write graph nodes and cards in the System Explorer format")
    s.add_argument("--into", help="folder to write to; a team graph repo (it has graph.config.json) is merged into, not overwritten")
    s.add_argument("--cards-url", help="web address of --into, for links to the cards (default: from its GitHub clone)")
    s.add_argument("--kb", help="kb.sqlite3 to find runbook and start links in, for a team repo (default: graph.config.json's kb_repo)")
    s.set_defaults(fn=cmd_export)

    s = sub.add_parser("score", help="compare a generated graph with a hand-built one")
    s.add_argument("--key", required=True, help="hand-built graph: folder, graph.json or URL")
    s.add_argument("--pred", required=True, help="generated graph folder")
    s.add_argument("--slice", required=True, help="score only key nodes mentioning this word")
    s.add_argument("--aliases", help="YAML map of generated id -> key id")
    s.add_argument("--show-aliases", action="store_true")
    s.add_argument("--through", help="comma-separated kinds to count writer->reader flows across, e.g. queue")
    s.set_defaults(fn=cmd_score)

    s = sub.add_parser("join", help="merge several studies into one graph, linking across them")
    s.add_argument("studies", nargs="+", help="study folders")
    s.add_argument("--into", required=True)
    s.add_argument("--merges", help="YAML map of node id -> node id the user confirmed are the same thing")
    s.add_argument("--cards-url", help="web address of --into, for links to the cards (default: from its GitHub clone)")
    s.add_argument("--kb", help="kb.sqlite3 to find runbook and start links in, for a team repo (default: graph.config.json's kb_repo)")
    s.add_argument("--edits", help="YAML of operator review edits: drop_edge, drop_node, add_edge, rename, note_edge, note_node")
    s.set_defaults(fn=cmd_join)

    s = sub.add_parser("retire", help="mark a unit obsolete (old code still in the repo); it drops out of the graph")
    s.add_argument("unit")
    s.add_argument("note", help="who said so and what replaced it")
    s.set_defaults(fn=cmd_retire)

    s = sub.add_parser("review", help="operator review of a generated graph, one item at a time")
    s.add_argument("action", choices=["next", "pending", "decide", "fact", "status"])
    s.add_argument("item", nargs="?", help="item id (decide), or the node a fact is about (fact)")
    s.add_argument("decision", nargs="?", help="accept, reject, fix or unsure (decide)")
    s.add_argument("--note")
    s.add_argument("--by", default="operator", help="who decided: operator, or the agent that checked the code (e.g. claude)")
    s.add_argument("--graph", required=True, help="generated graph folder; decisions are kept in review.json there")
    s.add_argument("--key", help="hand-built graph, used only to order the queue")
    s.add_argument("--aliases", help="YAML map of generated id -> key id")
    s.add_argument("--repo", help="only items whose source node comes from this repo")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("mcp", help="run as an MCP server over stdio")
    s.set_defaults(fn=cmd_mcp)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
