"""formats/check_graph.py and formats/graph.schema.json, against the example graph
with one thing broken at a time."""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

import jsonschema
import pytest

FORMATS = Path(__file__).parent.parent / "formats"
_spec = importlib.util.spec_from_file_location("check_graph", FORMATS / "check_graph.py")
check_graph = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_graph)

EXAMPLE = json.loads((FORMATS / "example-graph.json").read_text())
SCHEMA = json.loads((FORMATS / "graph.schema.json").read_text())


def _graph():
    return copy.deepcopy(EXAMPLE)


def _node(g, nid):
    return next(n for n in g["nodes"] if n["id"] == nid)


def _errors(g, draft=False):
    return check_graph.check(g, draft)[0]


def _warnings(g, draft=False):
    return check_graph.check(g, draft)[1]


def _schema_ok(g) -> bool:
    return not list(jsonschema.Draft202012Validator(SCHEMA).iter_errors(g))


def test_schema_is_valid():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)


def test_example_passes_both():
    assert _errors(_graph()) == []
    assert _schema_ok(_graph())


def test_missing_sources_is_an_error_when_reviewed_and_a_warning_in_a_draft():
    g = _graph()
    del _node(g, "event-search")["sources"]
    assert any("sources" in e for e in _errors(g))
    assert _errors(g, draft=True) == []
    assert any("sources" in w for w in _warnings(g, draft=True))


def test_missing_runs_on_is_a_gap():
    g = _graph()
    del _node(g, "event-search")["runs_on"]
    assert any("missing runs_on" in e for e in _errors(g))
    assert _errors(g, draft=True) == []


def test_runs_on_must_be_an_allowed_kind():
    g = _graph()
    _node(g, "event-search-classify")["runs_on"] = "compute-cluster"
    assert any("operation must run on a service" in e for e in _errors(g))


def test_site_has_no_runs_on():
    g = _graph()
    _node(g, "cloud")["runs_on"] = "observatory"
    assert any("a site doesn't run on anything" in e for e in _errors(g, draft=True))


def test_runs_on_loop():
    g = _graph()
    _node(g, "compute-cluster")["runs_on"] = "ingest-node"
    _node(g, "ingest-node")["runs_on"] = "compute-cluster"
    assert sum("runs_on loop" in e for e in _errors(g, draft=True)) == 1


def test_edge_targets_must_exist_and_not_repeat():
    g = _graph()
    _node(g, "archiver")["depends_on"].append({"target": "nowhere"})
    _node(g, "archiver")["depends_on"].append({"target": "event-db"})
    _node(g, "archiver")["flows_to"].append({"target": "archiver"})
    errors = _errors(g, draft=True)
    assert any("'nowhere' is not a node" in e for e in errors)
    assert any("lists 'event-db' twice" in e for e in errors)
    assert any("points at itself" in e for e in errors)


def test_duplicate_and_badly_formed_ids():
    g = _graph()
    g["nodes"].append(copy.deepcopy(_node(g, "cloud")))
    g["nodes"].append({**copy.deepcopy(_node(g, "cloud")), "id": "Cloud_2"})
    errors = _errors(g, draft=True)
    assert any("more than one node" in e for e in errors)
    assert any("kebab-case" in e for e in errors)
    assert not _schema_ok(g)  # the schema catches the bad id too


@pytest.mark.parametrize("text", [
    "Listens on 10.0.0.12.", "Talks to db-host:5432.", "Reads tcp://events.example.org.", "Serves on port 8080.",
])
def test_no_network_details_in_text(text):
    g = _graph()
    _node(g, "archiver")["summary"] = text
    assert any("leave addresses and ports out" in e for e in _errors(g, draft=True))


def test_no_network_details_in_edges():
    g = _graph()
    _node(g, "archiver")["depends_on"][0]["why"] = "writes to port 5432"
    assert any("depends_on[0]" in e for e in _errors(g, draft=True))


def test_deployment_rules():
    g = _graph()
    del _node(g, "event-db")["deployment"]
    _node(g, "ingest-node")["deployment"] = {"framework": "systemd", "name": "ingest"}
    _node(g, "event-queue")["deployment"] = {"framework": "kubernetes"}
    errors = _errors(g, draft=True)
    assert any("event-db: a database needs a deployment" in e for e in errors)
    assert any("ingest-node: only services" in e for e in errors)
    assert any("event-queue: deployment.name is required" in e for e in errors)


def test_unknown_framework_is_a_warning():
    g = _graph()
    _node(g, "archiver")["deployment"] = {"framework": "unknown"}
    assert _errors(g) == []
    assert any("framework unknown" in w for w in _warnings(g))


def test_unknown_field_is_an_error_in_both():
    g = _graph()
    _node(g, "archiver")["owner"] = "someone"
    assert any("unknown field 'owner'" in e for e in _errors(g, draft=True))
    assert not _schema_ok(g)


def test_urls_must_be_http():
    g = _graph()
    _node(g, "event-db")["config"] = ["/etc/db.conf"]
    _node(g, "archiver")["sources"][0]["ref"] = "wiki/Archive"
    errors = _errors(g, draft=True)
    assert any("config entry" in e for e in errors)
    assert any("sources[0].ref" in e for e in errors)
    assert not _schema_ok(g)


def test_manual_source_needs_no_ref_but_a_dated_check():
    g = _graph()
    _node(g, "object-store")["sources"][0]["checked"] = "Dec 2026"
    assert any("YYYY-MM-DD" in e for e in _errors(g))


def test_flow_cycle_warns_unless_marked_loop():
    g = _graph()
    _node(g, "archiver")["flows_to"].append({"target": "event-search", "what": "retries"})
    assert any("data-flow cycle" in w for w in _warnings(g))
    _node(g, "archiver")["flows_to"][-1]["loop"] = True
    assert not any("data-flow cycle" in w for w in _warnings(g))


def test_loop_only_on_flows():
    g = _graph()
    _node(g, "archiver")["depends_on"][0]["loop"] = True
    assert any("loop only applies to flows_to" in e for e in _errors(g))


def test_part_of_missing_is_only_a_warning():
    g = _graph()
    _node(g, "event-queue")["part_of"] = "search-system"
    assert _errors(g) == []
    assert any("part_of 'search-system'" in w for w in _warnings(g))


def test_other_top_level_keys_such_as_tours_are_ignored():
    g = _graph()
    g["tours"] = [{"id": "x", "steps": [{"node": "nowhere", "text": "On 10.0.0.1."}]}]
    assert _errors(g) == []
    assert _schema_ok(g)


def test_not_a_graph():
    assert _errors({"edges": []}) == ["the file must be a JSON object with a nodes list"]
    assert _errors([]) == ["the file must be a JSON object with a nodes list"]


def test_cli_exit_codes(tmp_path, capsys):
    good = tmp_path / "good.json"
    good.write_text(json.dumps(EXAMPLE))
    assert check_graph.main([str(good)]) == 0
    bad = _graph()
    del _node(bad, "event-search")["sources"]
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad))
    assert check_graph.main([str(path)]) == 1
    assert check_graph.main(["--draft", str(path)]) == 0
    assert "0 error(s)" in capsys.readouterr().out.splitlines()[-1]


def test_edge_sources_are_checked_like_node_sources():
    g = _graph()
    e = _node(g, "archiver")["depends_on"][0]
    e["sources"] = [{"kind": "wiki", "ref": "not-a-url"}, {"title": "no kind"}, {"kind": "manual", "checked": "soon"}]
    errors = _errors(g, draft=True)
    assert any("depends_on[0]: sources[0].ref" in m for m in errors)
    assert any("depends_on[0]: sources[1] needs a kind" in m for m in errors)
    assert any("depends_on[0]: sources[2].checked" in m for m in errors)
    assert not _schema_ok(g)


def test_edge_sources_are_optional():
    g = _graph()
    for n in g["nodes"]:
        for f in ("depends_on", "flows_to"):
            for e in n.get(f, []):
                e.pop("sources", None)
    assert _errors(g) == []
    assert _schema_ok(g)


def test_edge_unknown_field_and_address_in_source_title():
    g = _graph()
    e = _node(g, "archiver")["flows_to"][0]
    e["weight"] = 2
    e["sources"][0]["title"] = "Config on 10.0.0.5"
    errors = _errors(g, draft=True)
    assert any("flows_to[0] has unknown field 'weight'" in m for m in errors)
    assert any("flows_to[0].sources[0].title" in m for m in errors)
    assert not _schema_ok(g)


def test_sherlock_runs_the_same_checker_teams_do():
    # formats/ is what teams copy; the package needs its own copy to be installable.
    package_copy = Path(__file__).parent.parent / "sherlock" / "sources" / "check_graph.py"
    assert package_copy.read_text() == (FORMATS / "check_graph.py").read_text(), \
        "copy formats/check_graph.py over sherlock/sources/check_graph.py"


@pytest.mark.parametrize("value", [None, 1, True, "x", [], [1], {}, {"a": 1}, [{}], [None]])
def test_a_value_of_the_wrong_type_is_an_error_not_a_crash(value):
    fields = sorted(check_graph.NODE_FIELDS - {"id"})
    for nid in ("archiver", "event-db"):
        for f in fields:
            g = _graph()
            _node(g, nid)[f] = value
            check_graph.check(g)
        for f in ("depends_on", "flows_to"):
            for k in ("target", "why", "what", "loop", "sources"):
                g = _graph()
                _node(g, nid)[f] = [{"target": "cloud", k: value}]
                check_graph.check(g)


def test_review_as_a_list_is_reported():
    g = _graph()
    _node(g, "archiver")["review"] = ["one question", "another"]
    assert "archiver: review must be text" in _errors(g, draft=True)


def test_a_node_marked_for_review_is_checked_as_a_draft_in_a_reviewed_graph():
    g = _graph()
    archiver = _node(g, "archiver")
    del archiver["sources"], archiver["runs_on"]
    archiver["review"] = "Generated by sherlock-kit; check before merging."
    assert _errors(g) == []
    assert any("sources" in w for w in _warnings(g)) and any("missing runs_on" in w for w in _warnings(g))
    del archiver["review"]
    assert any("sources" in e for e in _errors(g)) and any("missing runs_on" in e for e in _errors(g))


@pytest.mark.parametrize("text", ["Docker API (tcp :2375)", "serves reports on <address>", "on host1 (<address>-7100)"])
def test_ports_and_redacted_addresses_are_refused(text):
    g = _graph()
    g["nodes"][0]["summary"] = text
    assert any("leave addresses and ports out" in e for e in _errors(g, draft=True))


def test_an_address_in_a_name_is_refused():
    g = _graph()
    g["nodes"][0]["name"] = "broker on db1:5432"
    assert any(": name contains" in e for e in _errors(g, draft=True))


@pytest.mark.parametrize("nid,bad", [("queue-addr1b2c3d-7000", True), ("queue-tcp-addr4f2c1a-9000", True),
                                     ("queue-tcp-node-6000", True), ("models-2019", False), ("pipeline-v3", False)])
def test_ids_built_from_addresses(nid, bad):
    g = _graph()
    g["nodes"][0]["id"] = nid
    assert any("built from an address" in e for e in _errors(g, draft=True)) == bad


@pytest.mark.parametrize("name,warned", [("/etc/ssl/private/service.pem", True), ("settings.yaml", True), ("/dev/md0", True),
                                         ("/data/archive/processed", False), ("Raw sensor data", False)])
def test_storage_that_looks_like_a_file_is_warned(name, warned):
    g = _graph()
    store = next(n for n in g["nodes"] if n["kind"] == "storage")
    store["name"] = name
    assert any("looks like a single file" in w for w in _warnings(g, draft=True)) == warned


def test_a_file_pattern_is_a_data_area_not_a_file():
    g = _graph()
    store = next(n for n in g["nodes"] if n["kind"] == "storage")
    store["name"] = "/data/processed/YYYY/MM/DD/*_model.npz"
    assert not any("looks like a single file" in w for w in _warnings(g, draft=True))
