from pathlib import Path

from sherlock_kit import engine, reach
from sherlock_kit.engine import Study


def _w(root: Path, rel: str, text: str = "") -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text)


def test_shell_launcher_reaches_the_python_it_runs(tmp_path):
    _w(tmp_path, "pkg/__init__.py")
    _w(tmp_path, "pkg/actors/__init__.py")
    _w(tmp_path, "pkg/actors/a.py", "class Alpha: pass\n")
    _w(tmp_path, "pipelines/run.sh", "#!/bin/bash\n# python /old/pipelines/stale.py\nbash inner.sh\n")
    _w(tmp_path, "pipelines/inner.sh", "python /home/u/repo/pipelines/main.py\n")
    _w(tmp_path, "pipelines/main.py", "from pkg.actors.a import Alpha\n")
    lines = reach.shell_commands(tmp_path, {"pipelines/run.sh"})
    assert lines == ["bash inner.sh", "python /home/u/repo/pipelines/main.py"]
    mods = reach.entry_modules(tmp_path, lines[1], {})
    assert mods == ["pipelines/main"]
    assert reach.reachable(tmp_path, mods) == {"pipelines/main.py", "pkg/__init__.py", "pkg/actors/__init__.py", "pkg/actors/a.py"}
    assert reach.class_module(tmp_path, ["Alpha"]) == ["pkg.actors.a"]


def test_top_level_server_and_exec_form_cmd(tmp_path):
    _w(tmp_path, "server.py", "from blueprints.events import blueprint\n")
    _w(tmp_path, "blueprints/__init__.py")
    _w(tmp_path, "blueprints/events.py")
    _w(tmp_path, "tools/collector", "#!/usr/bin/env python\nimport subprocess\n")
    assert reach.entry_modules(tmp_path, 'CMD ["python", "-m", "server"]', {}) == ["server"]
    assert "blueprints/events.py" in reach.reachable(tmp_path, ["server"])
    assert reach.entry_modules(tmp_path, "./tools/collector", {}) == ["tools/collector"]


def test_ipc_ids_are_local_to_the_repo(tmp_path):
    st = Study(tmp_path)
    st.s = {"units": [{"id": "a", "repo": "ingest"}, {"id": "b", "repo": "store"}]}
    res = {"kind": "queue", "name": "ipc://IngestExit"}
    assert st.resource_id(res, st._ipc_scope("a")) != st.resource_id(res, st._ipc_scope("b"))
    assert st.resource_id({"kind": "queue", "name": "tcp://h:5555"}, "ingest") == st.resource_id({"kind": "queue", "name": "tcp://h:5555"})


def test_a_route_group_operation_beats_its_parent_server_on_a_tie(tmp_path):
    st = Study(tmp_path)
    serve = lambda route: {"direction": "serve", "resource": {"kind": "http", "name": "web", "route": route}}
    st.s = {"units": [{"id": "web", "kind": "service", "repo": "r"}, {"id": "web-actions", "kind": "operation", "repo": "r"}],
            "service_cards": {"web": {"boundaries": [serve("/actions/*")]},
                              "web-actions": {"boundaries": [serve("/actions/*")]}}}
    assert st._server_for("/actions/api/fetch_action_rules/", "caller") == "web-actions"


def test_namespace_packages_resolve_from_the_repo_root(tmp_path):
    _w(tmp_path, "server.py", "from services.tns import TNSAgent\nimport services.calculate_transit as transit\n")
    _w(tmp_path, "services/tns/__init__.py", "from .agent import TNSAgent\n")
    _w(tmp_path, "services/tns/agent.py")
    _w(tmp_path, "services/calculate_transit.py")
    assert {"services/tns/agent.py", "services/calculate_transit.py"} <= reach.reachable(tmp_path, ["server"])


def test_called_names_find_their_server(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "_SERVICE_PREFIXES", ["platform"])
    st = Study(tmp_path)
    serve = lambda r: {"direction": "serve", "resource": {"kind": "http", "name": "x", "route": r}}
    st.s = {"units": [{"id": u, "kind": "service", "repo": "r"} for u in ("jobs", "platform-reports", "flows-api", "flows-managers")],
            "service_cards": {u: {"boundaries": [serve("/v/*")]} for u in ("jobs", "platform-reports", "flows-api", "flows-managers")}}
    assert st._server_named("platform-jobs", "c") == "jobs"
    assert st._server_named("reports", "c") == "platform-reports"
    assert st._server_named("flows", "c") is None
    assert st._server_named("flows-managers", "c") == "flows-managers"


def test_a_version_only_route_matches_only_at_the_start(tmp_path):
    st = Study(tmp_path)
    serve = lambda r: {"direction": "serve", "resource": {"kind": "http", "name": "x", "route": r}}
    st.s = {"units": [{"id": "auth", "kind": "service", "repo": "r"}], "service_cards": {"auth": {"boundaries": [serve("/v1/*")]}}}
    assert st._server_for("/api/v1/query", "c") is None
    assert st._server_for("/loki/api/v1/push", "c") is None
    assert st._server_for("/v1/auth/check", "c") == "auth"
