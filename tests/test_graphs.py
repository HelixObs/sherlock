"""Tests for sherlock.sources.graphs and the explore_systems tool (HTTP mocked with respx)."""

from __future__ import annotations

import pytest
import respx
from httpx import Response

from sherlock.sources import github_tokens, graphs
from sherlock.tools import dispatch
from sherlock.tools import graphs as tools_graphs

GRAPH = {
    "generated": "2026-10-30T13:08:33.424Z",
    "nodes": [
        {"id": "site-a", "name": "Site A", "kind": "site", "summary": "The main site."},
        {"id": "acme-archiver", "name": "acme-archiver", "kind": "host", "runs_on": "site-a",
         "summary": "Storage host."},
        {"id": "events-nfs", "name": "Events NFS", "kind": "storage", "runs_on": "acme-archiver",
         "summary": "Event directories."},
        {"id": "ingest-clients", "name": "Ingest Clients", "kind": "service", "runs_on": "site-a",
         "summary": "Upload, copy and deletion."},
        {"id": "ingest-client-upload", "name": "client-upload",
         "kind": "operation", "runs_on": "ingest-clients",
         "summary": "Submits new data for upload.",
         "runbook": "https://github.com/example-org/runbooks/tree/main/runbooks/client-upload",
         "depends_on": [{"target": "events-nfs", "why": "event directories"}],
         "flows_to": [{"target": "ingest-server-upload", "what": "upload payload"}],
         "path": "systems/nodes/operation/ingest-client-upload.yaml"},
        {"id": "ingest-server-upload", "name": "server-upload",
         "kind": "operation", "runs_on": "ingest-clients", "summary": "Uploads datasets."},
    ],
    "tours": [
        {"id": "ingest-dataset-lifecycle", "title": "Ingest dataset lifecycle",
         "steps": [{"node": "ingest-client-upload", "text": "New data is found on disk."}]},
    ],
}


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.setattr(graphs, "_state", {name: {"graph": None, "checked_at": 0.0} for name in graphs.GRAPHS})


@pytest.mark.asyncio
@respx.mock
async def test_operation_lookup_by_name_includes_neighbours():
    respx.get(graphs.EXPLORER_GRAPH_URL).mock(return_value=Response(200, json=GRAPH))

    result = await dispatch("explore_systems", {"node": "client-upload"})

    node = result["node"]
    assert node["id"] == "ingest-client-upload"
    assert node["upstream"] == [{"node": "events-nfs (storage)", "why": "event directories"}]
    assert node["downstream"] == [
        {"node": "ingest-server-upload (operation)", "receives": "upload payload"}
    ]
    assert node["runs_on_chain"] == ["ingest-clients (service)", "site-a (site)"]
    assert "tour_notes" not in node
    assert node["explorer_url"].endswith("?node=ingest-client-upload")
    assert "path" not in node


@pytest.mark.asyncio
@respx.mock
async def test_storage_lookup_shows_who_needs_it():
    respx.get(graphs.EXPLORER_GRAPH_URL).mock(return_value=Response(200, json=GRAPH))

    node = (await dispatch("explore_systems", {"node": "events-nfs"}))["node"]

    assert node["downstream"] == [
        {"node": "ingest-client-upload (operation)", "needs_it_for": "event directories"}
    ]
    assert node["runs_on_chain"] == ["acme-archiver (host)", "site-a (site)"]


@pytest.mark.asyncio
@respx.mock
async def test_partial_name_lists_matches():
    respx.get(graphs.EXPLORER_GRAPH_URL).mock(return_value=Response(200, json=GRAPH))

    result = await dispatch("explore_systems", {"node": "upload"})

    assert {m["id"] for m in result["matches"]} == {
        "ingest-client-upload", "ingest-server-upload",
    }
    assert "known_nodes" not in result


@pytest.mark.asyncio
@respx.mock
async def test_unknown_node_lists_every_node():
    respx.get(graphs.EXPLORER_GRAPH_URL).mock(return_value=Response(200, json=GRAPH))

    result = await dispatch("explore_systems", {"node": "kubernetes"})

    assert result["matches"] == []
    assert len(result["known_nodes"]) == len(GRAPH["nodes"])


@pytest.mark.asyncio
@respx.mock
async def test_failed_refresh_keeps_last_graph(monkeypatch):
    route = respx.get(graphs.EXPLORER_GRAPH_URL)
    route.mock(return_value=Response(200, json=GRAPH))
    assert (await graphs.graph())["generated"] == GRAPH["generated"]

    monkeypatch.setitem(graphs._state["explorer"], "checked_at", 0.0)
    route.mock(return_value=Response(503))
    assert (await graphs.graph())["generated"] == GRAPH["generated"]


RELEASE_URL = "https://github.com/acme/graphs/releases/download/code-graph/code-graph.json"
RELEASE_API = "https://api.github.com/repos/acme/graphs/releases/tags/code-graph"
ASSET_API = "https://api.github.com/repos/acme/graphs/releases/assets/7"


@pytest.mark.asyncio
@respx.mock
async def test_private_release_asset_is_fetched_with_the_token(monkeypatch):
    monkeypatch.setattr(graphs, "CODE_GRAPH_URL", RELEASE_URL)
    monkeypatch.setattr(github_tokens, "GITHUB_TOKEN", "t0ken")
    release = respx.get(RELEASE_API).mock(return_value=Response(
        200, json={"assets": [{"name": "other.json", "url": ASSET_API + "0"}, {"name": "code-graph.json", "url": ASSET_API}]},
    ))
    asset = respx.get(ASSET_API).mock(return_value=Response(200, json=GRAPH))

    g = await graphs.graph("code")

    assert g["graph"] == "code" and len(g["nodes"]) == len(GRAPH["nodes"])
    assert release.calls.last.request.headers["authorization"] == "Bearer t0ken"
    assert asset.calls.last.request.headers["accept"] == "application/octet-stream"


@pytest.mark.asyncio
@respx.mock
async def test_release_without_the_asset_gives_no_graph(monkeypatch):
    monkeypatch.setattr(graphs, "CODE_GRAPH_URL", RELEASE_URL)
    monkeypatch.setattr(github_tokens, "GITHUB_TOKEN", "t0ken")
    respx.get(RELEASE_API).mock(return_value=Response(200, json={"assets": []}))

    assert await graphs.graph("code") is None


@pytest.mark.asyncio
@respx.mock
async def test_release_url_without_a_token_is_fetched_directly(monkeypatch):
    monkeypatch.setattr(graphs, "CODE_GRAPH_URL", RELEASE_URL)
    monkeypatch.setattr(github_tokens, "GITHUB_TOKEN", "")
    respx.get(RELEASE_URL).mock(return_value=Response(200, json=GRAPH))

    assert (await graphs.graph("code"))["graph"] == "code"


@pytest.mark.asyncio
@respx.mock
async def test_no_graph_returns_error():
    respx.get(graphs.EXPLORER_GRAPH_URL).mock(return_value=Response(503))

    result = await dispatch("explore_systems", {"node": "acme-archiver"})

    assert "error" in result


CAUSES_GRAPH = {
    "generated": "2026-11-25T00:00:00Z",
    "nodes": [
        {"id": "site", "name": "site", "kind": "site", "summary": ""},
        {"id": "host", "name": "host", "kind": "host", "runs_on": "site", "summary": ""},
        {"id": "db", "name": "db", "kind": "database", "runs_on": "host", "summary": ""},
        {"id": "queue", "name": "queue", "kind": "queue", "runs_on": "host", "summary": ""},
        {"id": "writer", "name": "writer", "kind": "operation", "summary": "",
         "flows_to": [{"target": "db", "what": "rows"}]},
        {"id": "feeder", "name": "feeder", "kind": "operation", "summary": "",
         "flows_to": [{"target": "svc-a", "what": "work"}]},
        {"id": "svc-a", "name": "svc-a", "kind": "service", "summary": "",
         "depends_on": [{"target": "db", "why": "state"}, {"target": "queue", "why": "jobs"}]},
        {"id": "svc-b", "name": "svc-b", "kind": "service", "summary": "",
         "depends_on": [{"target": "db", "why": "state"}]},
        {"id": "svc-c", "name": "svc-c", "kind": "service", "summary": "",
         "depends_on": [{"target": "queue", "why": "jobs"}]},
        {"id": "svc-d", "name": "svc-d", "kind": "service", "runs_on": "host", "summary": ""},
        {"id": "op-d", "name": "op-d", "kind": "operation", "runs_on": "svc-d", "summary": "",
         "depends_on": [{"target": "db", "why": "state"}]},
    ],
    "tours": [],
}


def _ids(result: dict) -> list[str]:
    return [c["id"] for c in result["candidates"]]


def test_shared_dependency_ranks_first():
    result = graphs.shared_causes(CAUSES_GRAPH, ["svc-a", "svc-b"])

    top = result["candidates"][0]
    assert top["id"] == "db"
    assert top["explains"] == 2
    assert top["paths"] == {
        "svc-a": "svc-a —depends on (state) → db",
        "svc-b": "svc-b —depends on (state) → db",
    }
    assert "queue" not in _ids(result)[:2]


def test_what_feeds_a_dependency_is_not_a_cause():
    result = graphs.shared_causes(CAUSES_GRAPH, ["svc-b"])

    assert "writer" not in _ids(result)


def test_own_inputs_rank_after_dependencies():
    ids = _ids(graphs.shared_causes(CAUSES_GRAPH, ["svc-a"]))

    assert ids.index("feeder") > ids.index("db")
    assert ids.index("feeder") > ids.index("queue")


def test_healthy_nodes_drop_out_and_flag_what_they_rely_on():
    result = graphs.shared_causes(CAUSES_GRAPH, ["svc-a"], healthy=["db", "svc-c"])

    assert "db" not in _ids(result)
    queue = next(c for c in result["candidates"] if c["id"] == "queue")
    assert queue["also_relied_on_by_healthy"] == ["svc-c"]


def test_unresolved_symptom_asks_for_exact_ids():
    result = graphs.shared_causes(CAUSES_GRAPH, ["svc", "kubernetes"])

    assert set(result["unresolved"]) == {"svc", "kubernetes"}
    assert "candidates" not in result


def test_one_report_mapped_to_several_nodes_counts_once():
    flat = graphs.shared_causes(CAUSES_GRAPH, ["svc-a", "svc-b", "svc-c"])
    grouped = graphs.shared_causes(CAUSES_GRAPH, [["svc-a", "svc-c"], "svc-b"])

    assert flat["candidates"][0]["explains"] == 3
    assert grouped["symptoms"] == ["svc-a / svc-c", "svc-b"]
    assert grouped["candidates"][0]["id"] == "db"
    assert grouped["candidates"][0]["explains"] == 2
    host = next(c for c in grouped["candidates"] if c["id"] == "host")
    assert host["explains"] == 2


def test_node_and_what_it_runs_on_merge_into_one_report():
    result = graphs.shared_causes(CAUSES_GRAPH, ["db", "host", "svc-b"])

    assert result["symptoms"] == ["db / host", "svc-b"]


def test_reported_service_stands_for_its_operations():
    result = graphs.shared_causes(CAUSES_GRAPH, ["svc-d", "svc-b"])

    assert result["symptoms"] == ["svc-d / op-d", "svc-b"]
    top = result["candidates"][0]
    assert top["id"] == "db"
    assert top["paths"]["svc-d / op-d"] == "op-d —depends on (state) → db"


@pytest.mark.asyncio
@respx.mock
async def test_code_graph_links_node_yaml_and_drops_review_note():
    code = {**GRAPH, "nodes": [{**n, "path": f"systems/nodes/x/{n['id']}.yaml", "review": "Generated from code"}
                               for n in GRAPH["nodes"]]}
    respx.get(graphs.CODE_GRAPH_URL).mock(return_value=Response(200, json=code))
    result = await tools_graphs.explore_systems("ingest-client-upload", graph="code")
    node = result["node"]
    assert node["node_url"].endswith("generated/org/systems/nodes/x/ingest-client-upload.yaml")
    assert "explorer_url" not in node and "review" not in node and "graph_note" in node


@pytest.mark.asyncio
async def test_unknown_graph_is_an_error():
    assert "error" in await tools_graphs.explore_systems("x", graph="wiki")


INCIDENT_GRAPH = {"nodes": [
    {"id": "site", "name": "site", "kind": "site"},
    {"id": "cluster", "name": "cluster", "kind": "cluster", "runs_on": "site"},
    {"id": "frontend", "name": "frontend", "kind": "service", "runs_on": "cluster",
     "depends_on": [{"target": "nfs-path", "why": "raw data"}, {"target": "master", "why": "headers"}]},
    {"id": "ml", "name": "ml", "kind": "service", "runs_on": "cluster",
     "depends_on": [{"target": "nfs-path", "why": "raw data"}, {"target": "master", "why": "headers"},
                    {"target": "queue-ml", "why": "its work"}]},
    {"id": "localizer", "name": "localizer", "kind": "service", "runs_on": "cluster",
     "depends_on": [{"target": "master", "why": "headers"}]},
    {"id": "master", "name": "master", "kind": "service", "runs_on": "cluster",
     "depends_on": [{"target": "db", "why": "all its data"}]},
    {"id": "db", "name": "db", "kind": "database", "runs_on": "cluster"},
    {"id": "nfs", "name": "nfs", "kind": "storage", "runs_on": "site"},
    {"id": "nfs-path", "name": "raw path", "kind": "storage", "part_of": "nfs"},
    {"id": "jobs", "name": "jobs", "kind": "service", "runs_on": "cluster"},
    {"id": "queue-ml", "name": "ml", "kind": "queue", "part_of": "jobs"},
]}


def test_healthy_dependant_outranks_closeness():
    # localizer works and uses master directly, so the shared mount wins although master is closer
    ids = _ids(graphs.shared_causes(INCIDENT_GRAPH, ["frontend", "ml"], healthy=["localizer"]))
    assert ids.index("nfs") < ids.index("master")


def test_paths_do_not_run_through_healthy_nodes():
    result = graphs.shared_causes(INCIDENT_GRAPH, ["frontend", "ml"], healthy=["master"])
    assert "db" not in _ids(result)


def test_part_of_leads_to_the_container():
    paths = {c["id"]: c["paths"] for c in graphs.shared_causes(INCIDENT_GRAPH, ["ml"])["candidates"]}
    assert "is part of → jobs" in paths["jobs"]["ml"]


def test_exact_id_beats_same_name():
    result = graphs.shared_causes(INCIDENT_GRAPH, ["ml"])
    assert "unresolved" not in result


def test_shared_exact_name_also_lists_partial_matches():
    g = {"nodes": [
        {"id": "volume-cert-a", "name": "cert", "kind": "storage"},
        {"id": "volume-cert-b", "name": "cert", "kind": "storage"},
        {"id": "update-tls-certificates", "name": "update-tls-certificates", "kind": "operation"},
    ]}
    ids = [m["id"] for m in graphs.describe(g, "cert")["matches"]]
    assert ids[:2] == ["volume-cert-a", "volume-cert-b"] and "update-tls-certificates" in ids


@pytest.mark.asyncio
@respx.mock
async def test_an_unconfigured_graph_is_reported_without_a_fetch(monkeypatch):
    monkeypatch.setattr(graphs, "EXPLORER_GRAPH_URL", "")
    result = await dispatch("explore_systems", {"node": "db-01"})
    assert "could not be loaded" in result["error"]
    assert not respx.calls


def test_no_explorer_link_without_a_page_url(monkeypatch):
    monkeypatch.setattr(graphs, "EXPLORER_PAGE_URL", "")
    assert "explorer_url" not in graphs.describe(GRAPH, "events-nfs")["node"]


def test_a_node_links_its_file_when_the_graph_has_a_source_url(monkeypatch):
    monkeypatch.setattr(graphs, "EXPLORER_GRAPH_SOURCE_URL", "https://github.com/acme/graph/blob/main/")
    node = graphs.describe({**GRAPH, "nodes": [{**n, "path": f"systems/nodes/x/{n['id']}.yaml"} for n in GRAPH["nodes"]]},
                           "events-nfs")["node"]
    assert node["node_url"] == "https://github.com/acme/graph/blob/main/systems/nodes/x/events-nfs.yaml"


def test_only_nodes_the_explorer_page_shows_get_an_explorer_link(monkeypatch):
    monkeypatch.setattr(graphs, "EXPLORER_PAGE_URL", "https://acme.example/explorer")
    monkeypatch.setattr(graphs, "EXPLORER_PAGE_GRAPH_URL", "https://acme.example/graph.json")
    monkeypatch.setattr(graphs, "_state", {name: {"graph": None, "checked_at": 0.0} for name in graphs.GRAPHS})
    graphs._state["page"]["graph"] = {"nodes": [{"id": "events-nfs"}]}
    assert graphs.describe(GRAPH, "events-nfs")["node"]["explorer_url"] == "https://acme.example/explorer?node=events-nfs"
    assert "explorer_url" not in graphs.describe(GRAPH, "ingest-client-upload")["node"]


@pytest.mark.asyncio
@respx.mock
async def test_the_page_graph_is_fetched_with_the_explorer_graph(monkeypatch):
    monkeypatch.setattr(graphs, "EXPLORER_PAGE_GRAPH_URL", "https://acme.example/page-graph.json")
    page = respx.get("https://acme.example/page-graph.json").mock(return_value=Response(200, json={"nodes": [{"id": "events-nfs", "name": "e", "kind": "storage"}]}))
    respx.get(graphs.EXPLORER_GRAPH_URL).mock(return_value=Response(200, json=GRAPH))
    assert await graphs.graph("explorer") is not None
    assert page.called and graphs._on_page("events-nfs") and not graphs._on_page("ingest-client-upload")
