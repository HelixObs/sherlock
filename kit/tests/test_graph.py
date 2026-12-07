from sherlock_kit import graph

KEY = {
    "svc": {"id": "svc", "kind": "service", "runs_on": "cluster", "depends_on": [{"target": "db"}], "flows_to": [{"target": "store"}]},
    "db": {"id": "db", "kind": "database"},
    "store": {"id": "store", "kind": "storage"},
    "other": {"id": "other", "kind": "service", "depends_on": [{"target": "db"}]},
}


def test_score_ignores_direction_and_type_and_uses_aliases():
    pred = {
        "my-svc": {"id": "my-svc", "kind": "service", "runs_on": "cluster", "flows_to": [{"target": "db"}]},
        "db": {"id": "db", "kind": "database", "depends_on": [{"target": "unknown"}]},
    }
    s = graph.score(KEY, pred, {"svc", "db"}, {"my-svc": "svc"})
    assert s.matched == [("db", "svc")]
    assert s.key_edges == 3 and s.predicted_edges == 2
    assert s.placement == {"svc": ("cluster", "cluster"), "db": (None, None)}
    assert {e[2] for e in s.missed} == {"store", "db"}
