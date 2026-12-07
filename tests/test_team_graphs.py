"""Team graphs listed in the site graph, fetched, checked and merged."""

from __future__ import annotations

import copy
import json

import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Response

from sherlock.sources import github_tokens, graphs
from sherlock.tools import dispatch

SITE_URL = "https://systems.example.org/graph.json"
SRC = [{"kind": "doc", "ref": "https://docs.example.org/x"}]

SITE = {
    "generated": "2026-12-05T00:00:00Z",
    "nodes": [
        {"id": "site-a", "name": "Site A", "kind": "site", "summary": "The site.", "sources": SRC},
        {"id": "shared-cluster", "name": "Shared cluster", "kind": "cluster", "runs_on": "site-a",
         "summary": "Machines every team uses.", "sources": SRC},
    ],
}
TEAM_LIST = """\
# name    graph
ingest    https://github.com/ingest-org/graph/releases/latest/download/graph.json

archive   https://archive.example.org/graph.json
"""
INGEST = {"nodes": [
    {"id": "ingest-host", "name": "Ingest host", "kind": "host", "runs_on": "shared-cluster",
     "summary": "Receives data.", "sources": SRC},
    {"id": "ingest-disk", "name": "Ingest disk", "kind": "storage", "runs_on": "ingest-host",
     "summary": "Holds incoming data.", "sources": SRC,
     "flows_to": [{"target": "archive-store", "what": "finished files"}]},
]}
ARCHIVE = {"nodes": [
    {"id": "archive-store", "name": "Archive store", "kind": "storage", "runs_on": "shared-cluster",
     "summary": "Keeps everything.", "sources": SRC,
     "depends_on": [{"target": "ingest-disk", "why": "reads what is finished"}]},
]}
RELEASE_API = "https://api.github.com/repos/ingest-org/graph/releases/latest"
ASSET_API = "https://api.github.com/repos/ingest-org/graph/releases/assets/9"


@pytest.fixture(autouse=True)
def site(monkeypatch, tmp_path):
    monkeypatch.setattr(graphs, "_state", {name: {"graph": None, "checked_at": 0.0} for name in graphs.GRAPHS})
    monkeypatch.setattr(graphs, "TEAM_GRAPHS_DIR", str(tmp_path / "team-graphs"))
    tokens = tmp_path / "tokens"
    tokens.mkdir()
    (tokens / "ingest-org").write_text("ingest-token")
    monkeypatch.setattr(github_tokens, "GITHUB_TOKENS_DIR", str(tokens))
    team_list = tmp_path / "team-graphs.txt"
    team_list.write_text(TEAM_LIST)
    monkeypatch.setattr(graphs, "TEAM_GRAPHS_FILE", str(team_list))
    respx.get(SITE_URL).mock(return_value=Response(200, json=SITE))
    return tmp_path


def _serve(ingest=INGEST, archive=ARCHIVE):
    respx.get(RELEASE_API).mock(return_value=Response(200, json={"assets": [{"name": "graph.json", "url": ASSET_API}]}))
    respx.get(ASSET_API).mock(return_value=ingest if isinstance(ingest, Response) else Response(200, json=ingest))
    respx.get("https://archive.example.org/graph.json").mock(
        return_value=archive if isinstance(archive, Response) else Response(200, json=archive))


async def _refresh():
    graphs._state["explorer"]["checked_at"] = 0.0
    graphs._state["explorer"]["graph"] = None
    return await graphs.graph()


@pytest.mark.asyncio
@respx.mock
async def test_team_graphs_are_merged_with_the_owners_token(site):
    _serve()

    g = await graphs.graph()

    assert {n["id"] for n in g["nodes"]} == {"site-a", "shared-cluster", "ingest-host", "ingest-disk", "archive-store"}
    assert g["node_teams"]["ingest-disk"] == "ingest" and "site-a" not in g["node_teams"]
    assert respx.calls[1].request.headers["authorization"] == "Bearer ingest-token"
    status = graphs.team_status()
    assert status["ingest"]["state"] == status["archive"]["state"] == "current"
    assert status["ingest"]["nodes"] == 2
    saved = json.loads((site / "team-graphs" / "ingest.json").read_text())
    assert saved["graph"] == INGEST


@pytest.mark.asyncio
@respx.mock
async def test_a_node_shows_its_team_and_cross_team_neighbours():
    _serve()

    result = await dispatch("explore_systems", {"node": "archive-store"})

    node = result["node"]
    assert node["team"] == "archive"
    assert {"node": "ingest-disk (storage)", "why": "reads what is finished"} in node["upstream"]
    assert node["runs_on_chain"] == ["shared-cluster (cluster)", "site-a (site)"]


@pytest.mark.asyncio
@respx.mock
async def test_a_failing_team_graph_falls_back_to_its_last_good_copy():
    _serve()
    await graphs.graph()
    broken = copy.deepcopy(INGEST)
    del broken["nodes"][0]["sources"]
    broken["nodes"].append({"id": "ingest-new", "name": "New", "kind": "host", "runs_on": "shared-cluster",
                            "summary": "Not reviewed.", "sources": SRC})
    _serve(ingest=broken)

    g = await _refresh()

    assert "ingest-new" not in {n["id"] for n in g["nodes"]}
    st = graphs.team_status()["ingest"]
    assert st["state"] == "last good copy"
    assert st["problems"] == ["latest: ingest-host: add at least one entry under sources (where this comes from)"]

@pytest.mark.asyncio
@respx.mock
async def test_the_last_good_copy_survives_a_restart(site):
    _serve()
    await graphs.graph()
    graphs._last_good.clear()  # a restart: only the data volume is left
    _serve(ingest=Response(503))

    g = await _refresh()

    assert "ingest-disk" in {n["id"] for n in g["nodes"]}
    st = graphs.team_status()["ingest"]
    assert st["state"] == "last good copy" and st["problems"] == ["fetching it returned HTTP 503"]


@pytest.mark.asyncio
@respx.mock
async def test_a_team_left_out_does_not_take_the_teams_that_point_at_it_down():
    _serve(ingest=Response(404))

    g = await graphs.graph()

    ids = {n["id"] for n in g["nodes"]}
    assert "archive-store" in ids and "ingest-disk" not in ids
    archive = next(n for n in g["nodes"] if n["id"] == "archive-store")
    assert archive["depends_on"] == []
    status = graphs.team_status()
    assert status["ingest"]["state"] == "left out"
    assert status["archive"]["state"] == "current"
    assert status["archive"]["dropped"] == ["archive-store: depends_on 'ingest-disk', which no graph has"]


@pytest.mark.asyncio
@respx.mock
async def test_a_team_that_reuses_an_id_is_left_out():
    clash = copy.deepcopy(ARCHIVE)
    clash["nodes"].append({"id": "ingest-host", "name": "Mine", "kind": "host", "runs_on": "shared-cluster",
                           "summary": "Also mine.", "sources": SRC})
    _serve(archive=clash)

    g = await graphs.graph()

    assert g["node_teams"]["ingest-host"] == "ingest"
    st = graphs.team_status()["archive"]
    assert st["state"] == "left out"
    assert st["problems"] == ["latest: uses ids the site graph or another team already has: ingest-host"]


@pytest.mark.asyncio
@respx.mock
async def test_a_bad_id_or_a_runs_on_loop_rules_the_team_out():
    loop = {"nodes": [
        {"id": "a-host", "name": "A", "kind": "host", "runs_on": "b-host", "summary": "A.", "sources": SRC},
        {"id": "b-host", "name": "B", "kind": "host", "runs_on": "a-host", "summary": "B.", "sources": SRC},
    ]}
    _serve(ingest={"nodes": [{"id": "Bad_Id", "name": "x", "kind": "host", "summary": "x"}]}, archive=loop)

    await graphs.graph()

    status = graphs.team_status()
    assert status["ingest"]["state"] == status["archive"]["state"] == "left out"
    assert "lowercase kebab-case" in status["ingest"]["problems"][0]
    assert any("runs_on loop" in p for p in status["archive"]["problems"])


@pytest.mark.asyncio
@respx.mock
async def test_health_shows_team_graphs_and_tokens():
    from sherlock.api.app import app

    _serve()
    await graphs.graph()

    body = TestClient(app).get("/health").json()

    assert body["team_graphs"]["ingest"]["state"] == "current"
    assert body["github_tokens"]["ingest-org"]["works"] is True
    assert "ingest-token" not in json.dumps(body)


@pytest.mark.asyncio
@respx.mock
async def test_a_team_graph_of_the_wrong_shape_is_left_out_not_a_crash():
    odd = copy.deepcopy(ARCHIVE)
    odd["nodes"][0]["review"] = ["a list", "not text"]
    odd["nodes"][0]["depends_on"] = "ingest-disk"
    _serve(archive=odd)

    g = await graphs.graph()

    assert "ingest-disk" in {n["id"] for n in g["nodes"]}
    st = graphs.team_status()["archive"]
    assert st["state"] == "left out"
    assert "latest: archive-store: review must be text" in st["problems"]


@pytest.mark.asyncio
@respx.mock
async def test_a_bad_line_in_the_team_list_is_skipped_and_shown(site):
    (site / "team-graphs.txt").write_text(TEAM_LIST + "Bad_Name https://x.org/g.json\n"
                                          "archive https://elsewhere.org/g.json\n"
                                          "solo\n"
                                          "ftp-team ftp://x.org/g.json\n")
    _serve()

    g = await graphs.graph()

    assert "archive-store" in {n["id"] for n in g["nodes"]}
    assert graphs.team_status()["archive"]["graph"] == "https://archive.example.org/graph.json"
    assert graphs.team_file_problems() == [
        "line 5: 'Bad_Name' must be lowercase kebab-case",
        "line 6: archive is listed twice",
        "line 7: expected a name and a URL, separated by spaces",
        "line 8: the graph must be an http(s) URL",
    ]


@pytest.mark.asyncio
@respx.mock
async def test_a_site_without_a_team_list_has_no_team_graphs(site, monkeypatch):
    monkeypatch.setattr(graphs, "TEAM_GRAPHS_FILE", str(site / "nowhere.txt"))

    g = await graphs.graph()

    assert {n["id"] for n in g["nodes"]} == {"site-a", "shared-cluster"}
    assert graphs.team_status() == {} and graphs.team_file_problems() == []


@pytest.mark.asyncio
@respx.mock
async def test_without_a_team_list_no_team_graph_is_fetched(monkeypatch):
    monkeypatch.setattr(graphs, "TEAM_GRAPHS_FILE", "")

    g = await graphs.graph()

    assert len(g["nodes"]) == 2 and len(respx.calls) == 1
