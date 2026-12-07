from pathlib import Path

import yaml

from sherlock_kit.review import Review


def _node(root: Path, n: dict):
    p = root / "systems" / "nodes" / n["kind"] / f"{n['id']}.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(n))


def test_review_orders_new_first_groups_queues_and_keeps_decisions(tmp_path):
    g, k = tmp_path / "g", tmp_path / "k"
    _node(g, {"id": "a", "kind": "service", "repo": "https://github.com/o/r", "sources": [{"kind": "code", "ref": "x.py", "covers": ["depends_on"]}],
              "depends_on": [{"target": "b", "why": "calls b"}, {"target": "db", "why": "reads"}],
              "flows_to": [{"target": f"q{i}", "what": "puts"} for i in range(3)]})
    for nid, kind in [("b", "service"), ("db", "database"), ("q0", "queue"), ("q1", "queue"), ("q2", "queue"), ("c", "service")]:
        _node(g, {"id": nid, "kind": kind})
    _node(k, {"id": "a", "kind": "service", "depends_on": [{"target": "db"}, {"target": "c", "why": "old link"}]})
    _node(k, {"id": "db", "kind": "database"})
    _node(k, {"id": "c", "kind": "service"})
    r = Review(g, str(k), repo="r")
    types = [i["type"] for i in r.items()]
    assert types == ["new", "new-group", "explorer-only", "agrees"]
    first = r.next()
    assert first["title"] == "a depends on b" and first["edges"][0]["evidence"] == ["x.py"]
    assert not r.decide(first["id"], "fix")["ok"]
    assert r.decide(first["id"], "accept")["next"]["type"] == "new-group"
    assert Review(g, str(k)).status()["new_edges_accepted"] == 1
