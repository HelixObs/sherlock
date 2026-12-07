import json
from pathlib import Path

import yaml

from sherlock_kit import team
from sherlock_kit.engine import Study
from test_engine import _repo


def _study(tmp: Path) -> Study:
    """writer -> postgres, reader -> writer over HTTP, both on demo-cluster."""
    _repo(tmp)
    st = Study(tmp / "work")
    st.init("org", "demo", ["demo"], [], None, tmp / "repos")
    st.submit(st.next_task()["id"], {"units": [
        {"id": "demo-writer", "name": "writer", "kind": "service", "summary": "writes", "repo": "demo", "deployables": ["stack.yml#L2"]},
        {"id": "demo-reader", "name": "reader", "kind": "service", "summary": "reads", "repo": "demo", "deployables": ["stack.yml#L10"]}]})
    assert st.submit(st.next_task()["id"], {"service": "demo-writer", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "write", "resource": {"kind": "postgres", "name": "events", "database": "demo"}, "purpose": "Stores events",
         "evidence": ["app/writer.py#L6"]}]})["ok"]
    assert st.submit(st.next_task()["id"], {"service": "demo-reader", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "call", "resource": {"kind": "http", "name": "demo-writer"}, "purpose": "Reads events", "evidence": ["app/reader.py#L4"]}]})["ok"]
    while (t := st.next_task())["type"] != "done":
        if t["type"] == "resolve_gaps":
            st.submit(t["id"], {"resolutions": {g: {"resolution": "ignore", "note": "test"} for g in t["context"]["gaps"]}})
        else:
            st.submit(t["id"], {"nodes": [{"id": "demo-cluster", "name": "c", "kind": "cluster", "summary": "s", "evidence": ["stack.yml#L8"]}],
                                "placements": [{"node": u, "runs_on": "demo-cluster", "evidence": ["stack.yml#L8"]}
                                               for u in ("demo-writer", "demo-reader")]})
    return st


def _team_repo(tmp: Path) -> Path:
    repo = tmp / "team"
    (repo / "systems" / "nodes" / "service").mkdir(parents=True)
    (repo / "graph.config.json").write_text(json.dumps({"team": "demo", "site_graph": "https://example.org/graph.json"}))
    (repo / ".cache").mkdir()
    (repo / ".cache" / "site-graph.json").write_text(json.dumps({"nodes": [
        {"id": "demo-cluster", "name": "Demo cluster", "kind": "cluster", "runs_on": "site", "summary": "s"}]}))
    (repo / "systems" / "nodes" / "service" / "writer.yaml").write_text(yaml.safe_dump({
        "id": "writer", "name": "Writer", "kind": "service", "runs_on": "demo-cluster", "summary": "Writes events; restart it with the runbook.",
        "runbook": "https://wiki.example.org/Writer", "sources": [{"kind": "wiki", "ref": "https://wiki.example.org/Writer"}]}))
    return repo


def _node(repo: Path, nid: str) -> dict | None:
    hits = list((repo / "systems" / "nodes").glob(f"*/{nid}.yaml"))
    return yaml.safe_load(hits[0].read_text()) if hits else None


def test_the_kit_adds_its_nodes_and_suggests_which_are_the_teams(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    r = team.export_into(st, repo)
    assert set(r["added"]) == {"demo-writer", "demo-reader", "demo-postgres"}
    assert r["shared"] == ["demo-cluster"] and _node(repo, "demo-cluster") is None  # the site has it
    assert _node(repo, "demo-reader")["review"] == Study.REVIEW
    assert {"kit": "demo-writer", "theirs": "writer"} == {k: r["suggest_same"][0][k] for k in ("kit", "theirs")}
    assert (repo / "systems" / "cards" / "services" / "demo-writer.yaml").exists()
    assert _node(repo, "writer")["runbook"] == "https://wiki.example.org/Writer"  # untouched

    # The team confirms: the kit's demo-writer is their writer.
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer"}}))
    r = team.export_into(st, repo)
    assert _node(repo, "demo-writer") is None and "demo-writer" not in r["added"]
    writer = _node(repo, "writer")
    assert writer["summary"] == "Writes events; restart it with the runbook." and writer["runbook"].endswith("/Writer")
    assert {"target": "demo-postgres", "what": "Stores events"} in writer["flows_to"]
    assert writer["review"].startswith(team.ADDS + "flows_to demo-postgres")
    assert r["added_to"] == {"writer": ["flows_to demo-postgres", "repo"]}
    assert _node(repo, "demo-reader")["depends_on"][0]["target"] == "writer"
    assert not r["suggest_same"]

    # A person reviews the reader and drops its edge to writer for good; the kit's untouched nodes stay as they are.
    reader = _node(repo, "demo-reader")
    del reader["review"]
    reader["depends_on"] = []
    (repo / "systems" / "nodes" / "service" / "demo-reader.yaml").write_text(yaml.safe_dump(reader))
    writer.pop("review")
    (repo / "systems" / "nodes" / "service" / "writer.yaml").write_text(yaml.safe_dump(writer))
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer"},
                                                    "drop_edge": [{"node": "demo-reader", "field": "depends_on", "target": "writer"}]}))
    r = team.export_into(st, repo)
    assert _node(repo, "demo-reader")["depends_on"] == [] and "review" not in _node(repo, "demo-reader")
    assert "review" not in _node(repo, "writer") and r["added_to"] == {}
    assert r["rewritten"] == [] and r["added"] == []


def test_kit_nodes_the_study_no_longer_finds_are_removed_but_reviewed_ones_stay(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    team.export_into(st, repo)
    reviewed = _node(repo, "demo-reader")
    del reviewed["review"]
    (repo / "systems" / "nodes" / "service" / "demo-reader.yaml").write_text(yaml.safe_dump(reviewed))
    (repo / team.CONFIG).write_text(yaml.safe_dump({"drop_node": ["demo-postgres", "demo-reader"]}))
    r = team.export_into(st, repo)
    assert r["removed"] == ["demo-postgres"] and _node(repo, "demo-postgres") is None
    assert _node(repo, "demo-reader") == reviewed
    assert all(e["target"] != "demo-postgres" for e in _node(repo, "demo-writer").get("flows_to", []))


def test_runbook_and_start_links_come_from_the_wiki_readmes_and_playbooks(tmp_path):
    import sqlite3
    from sherlock_kit import links
    kb = tmp_path / "kb.sqlite3"
    db = sqlite3.connect(kb)
    db.executescript("""
        CREATE VIRTUAL TABLE pages USING fts5(title, content, source, reference UNINDEXED, tier UNINDEXED, edited UNINDEXED);
        CREATE TABLE entities (name TEXT PRIMARY KEY, entity_type TEXT, aliases TEXT);
        CREATE TABLE entity_docs (entity_name TEXT, doc_title TEXT, relevance TEXT);
        INSERT INTO pages VALUES ('Event writer', 'How the writer works', 'mediawiki', 'https://wiki.example.org/Event_writer', 'ops', '');
        INSERT INTO pages VALUES ('Old notes', 'writer history', 'mediawiki', 'https://wiki.example.org/Old', 'archive', '');
        INSERT INTO pages VALUES ('Restarting the reader', 'Restart reader with the script', 'mediawiki', 'https://wiki.example.org/Reader#Restart', 'runbook', '');
        INSERT INTO entities VALUES ('event writer', 'service', '["writer"]');
        INSERT INTO entity_docs VALUES ('event writer', 'Event writer', 'primary');
        INSERT INTO entity_docs VALUES ('event writer', 'Old notes', 'secondary');
    """)
    db.commit()
    code = tmp_path / "code"
    code.mkdir()
    (code / "README.md").write_text("# Writer\n\n## Install\n\n## Restarting the writer\n\nRun it again.\n")
    deploy = tmp_path / "deploy"
    (deploy / "roles" / "writer" / "tasks").mkdir(parents=True)
    (deploy / "roles" / "writer" / "tasks" / "main.yml").write_text("- name: restart writer\n  systemd: {name: writer, state: restarted}\n")
    (deploy / "roles" / "other.yml").write_text("- name: unrelated\n")
    repos = {"code": (code, "https://github.com/org/code", "subsystem"), "deploy": (deploy, "https://github.com/org/deploy", "deploy")}
    nodes = {
        "writer": {"id": "writer", "name": "writer", "kind": "service", "repo": "https://github.com/org/code"},
        "reader": {"id": "reader", "name": "reader", "kind": "service", "runbook": "https://wiki.example.org/Reader",
                   "deployment": {"framework": "systemd", "start": "https://wiki.example.org/Reader#Restart"}},
        "events-db": {"id": "events-db", "name": "events", "kind": "database", "runbook": "https://x.org/db",
                      "deployment": {"framework": "other", "start": "https://x.org/db#start"}},
        "site-a": {"id": "site-a", "name": "Site A", "kind": "site"},
    }
    got = {(s["node"], s["field"]): [c["ref"] for c in s["candidates"]] for s in links.suggest(nodes, kb, repos)}
    assert set(got) == {("writer", "runbook"), ("writer", "deployment.start")}
    assert got[("writer", "runbook")] == ["https://wiki.example.org/Event_writer",
                                          "https://github.com/org/code/blob/HEAD/README.md#restarting-the-writer"]
    assert got[("writer", "deployment.start")][0] == "https://github.com/org/deploy/blob/HEAD/roles/writer/tasks/main.yml"
    assert "https://wiki.example.org/Old" not in sum(got.values(), [])  # archive pages are not runbooks


def test_the_export_reports_link_suggestions(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    (tmp_path / "repos" / "demo" / "README.md").write_text("# Demo\n\n## Deploying\n\nUse the stack.\n\n## Restarting the reader\n\nRun it.\n")
    r = team.export_into(st, repo)
    reader = [x for x in r["suggest_links"] if x["node"] == "demo-reader" and x["field"] == "runbook"][0]
    # the repo holds several systems, so only the section that names the reader is offered for it
    assert [c["ref"] for c in reader["candidates"]] == ["https://github.com/org/demo/blob/HEAD/README.md#restarting-the-reader"]


def test_a_title_must_name_the_system_and_mentions_are_not_enough():
    from sherlock_kit import links
    assert links._named("Replicate files: restarting", ["replicate-files"])
    assert links._named("Restart the archiver-delete worker", ["archiver-delete", "delete"])
    assert not links._named("Uploader runbook", ["scheduler"])
    assert links._names({"id": "archiver-replicate-files", "name": "replicate-files", "kind": "operation",
                         "repo": "https://github.com/org/archiver"}) == ["replicate-files", "archiver-replicate-files"]
    assert "run" not in links._names({"id": "batch-run", "name": "Batch run", "kind": "service"})
    assert "run" in links._names({"id": "batch-run", "name": "Batch run", "kind": "service"}, short=True)


def test_runbook_base_fills_the_runbook_named_after_an_operation(tmp_path, monkeypatch):
    from sherlock_kit import links
    base = "https://github.com/org/ops/tree/main/runbooks"
    folders = {"delete": f"{base}/delete", "replicate files": f"{base}/replicate-files"}
    assert links.runbook_for({"id": "archiver-delete", "name": "delete", "kind": "operation"}, folders) == f"{base}/delete"
    assert links.runbook_for({"id": "x-replicate-files", "name": "replicate-files", "kind": "operation"}, folders).endswith("/replicate-files")
    assert links.runbook_for({"id": "scheduler", "name": "Scheduler", "kind": "service"}, folders) is None
    assert links.runbook_for({"id": "delete-host", "name": "delete", "kind": "host"}, folders) is None  # not runnable
    assert links._in_folder("https://github.com/org/ops/blob/main/runbooks/delete/README.md", base)
    assert not links._in_folder("https://github.com/org/other/blob/main/runbooks/delete/README.md", base)

    st, repo = _study(tmp_path), _team_repo(tmp_path)
    (repo / "graph.config.json").write_text(json.dumps({"team": "demo", "site_graph": "https://example.org/graph.json", "runbook_base": base}))
    monkeypatch.setattr(links, "runbook_folders", lambda b: {"writer": f"{b}/writer", "reader": f"{b}/reader"})
    r = team.export_into(st, repo)
    assert _node(repo, "writer")["runbook"] == "https://wiki.example.org/Writer"  # a person's own runbook is kept
    assert _node(repo, "demo-reader")["runbook"] == f"{base}/reader"  # the kit's node gets the matching folder
    assert not any(x["node"] == "demo-reader" and x["field"] == "runbook" for x in r["suggest_links"])
    assert team.export_into(st, repo)["rewritten"] == []  # stable on the next export


def test_the_kits_note_joins_a_teams_own_review_as_text(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    path = repo / "systems" / "nodes" / "service" / "writer.yaml"
    writer = yaml.safe_load(path.read_text())
    writer["review"] = "Is the runbook current?\n\nAsk ops about the restart order."
    path.write_text(yaml.safe_dump(writer))
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer"}}))
    team.export_into(st, repo)
    first = _node(repo, "writer")["review"]
    assert isinstance(first, str)
    assert first.startswith("Is the runbook current?\n\nAsk ops about the restart order.\n\n" + team.ADDS)
    team.export_into(st, repo)
    assert _node(repo, "writer")["review"] == first


def test_unanswered_suggestions_come_back_on_the_next_export(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    first = team.export_into(st, repo)["suggest_same"]
    assert first and team.export_into(st, repo)["suggest_same"] == first


def test_a_teams_operation_gets_no_deployment_from_the_kits_service(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    path = repo / "systems" / "nodes" / "service" / "writer.yaml"
    writer = yaml.safe_load(path.read_text())
    path.unlink()
    (repo / "systems" / "nodes" / "operation").mkdir()
    (repo / "systems" / "nodes" / "operation" / "writer.yaml").write_text(yaml.safe_dump({**writer, "kind": "operation"}))
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer"}}))
    r = team.export_into(st, repo)
    assert "deployment" not in _node(repo, "writer") and "deployment" not in r["added_to"]["writer"]


def test_a_later_same_also_renames_what_the_kit_added_to_a_teams_node(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer"}}))
    team.export_into(st, repo)
    assert {"target": "demo-postgres", "what": "Stores events"} in _node(repo, "writer")["flows_to"]

    # Later the team says the kit's demo-postgres is their own events database.
    db = repo / "systems" / "nodes" / "database"
    db.mkdir(exist_ok=True)
    (db / "events-db.yaml").write_text(yaml.safe_dump({"id": "events-db", "name": "Events DB", "kind": "database",
                                                        "runs_on": "demo-cluster", "summary": "s", "part_of": "demo-postgres"}))
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer", "demo-postgres": "events-db"}}))
    team.export_into(st, repo)
    assert [e["target"] for e in _node(repo, "writer")["flows_to"]] == ["events-db"]
    assert "part_of" not in _node(repo, "events-db") and _node(repo, "demo-postgres") is None


def test_a_later_drop_also_removes_what_the_kit_added_to_a_teams_node(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer"}}))
    team.export_into(st, repo)
    assert any(e["target"] == "demo-postgres" for e in _node(repo, "writer")["flows_to"])
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer"}, "drop_node": ["demo-postgres"]}))
    team.export_into(st, repo)
    assert _node(repo, "demo-postgres") is None
    assert not any(e["target"] == "demo-postgres" for e in _node(repo, "writer").get("flows_to") or [])


def test_a_different_answer_still_holds_after_the_kit_node_is_renamed(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    assert {"kit": "demo-writer", "theirs": "writer"} == {k: team.export_into(st, repo)["suggest_same"][0][k] for k in ("kit", "theirs")}
    (repo / team.CONFIG).write_text(yaml.safe_dump({"different": [["demo-writer", "writer"]], "same": {"demo-writer": "writer-two"}}))
    r = team.export_into(st, repo)
    assert not any(x["theirs"] == "writer" and x["kit"] == "writer-two" for x in r["suggest_same"])


def test_exported_text_has_no_addresses_left(tmp_path):
    st = _study(tmp_path)
    assert st._scrub_text("Pushes to the broker (10.1.2.3:7100) daily") == "Pushes to the broker daily"
    assert st._scrub_text("Triggers dumps via tunnels (<address>-7100) at each site") == "Triggers dumps via tunnels at each site"
    assert st._scrub_text("Connects to tcp://10.1.2.3:9000 and republishes") == "Connects to its configured address and republishes"
    assert "<address>" not in st._scrub_text("Serves reports on <address>.")


def test_ids_from_addresses_get_plain_ids_and_old_answers_still_apply(tmp_path):
    st = _study(tmp_path)
    nodes = {
        "queue-tcp-addr4f2c1a-9000": {"id": "queue-tcp-addr4f2c1a-9000", "name": "Ingest to archive events", "kind": "queue",
                                      "depends_on": [], "flows_to": []},
        "demo-writer": {"id": "demo-writer", "name": "w", "kind": "service", "depends_on": [],
                        "flows_to": [{"target": "queue-tcp-addr4f2c1a-9000", "what": "events"}]},
        "path-etc-app-settings-yaml": {"id": "path-etc-app-settings-yaml", "name": "/etc/app/settings.yaml", "kind": "storage",
                                       "depends_on": [], "flows_to": []},
        "path-etc-ssl-service-pem": {"id": "path-etc-ssl-service-pem", "name": "/etc/ssl/service.pem", "kind": "storage",
                                     "depends_on": [], "flows_to": []},
    }
    for n in list(nodes.values()):
        if n["kind"] == "service":
            n["depends_on"] = [{"target": "path-etc-app-settings-yaml", "why": "config"}, {"target": "path-etc-ssl-service-pem", "why": "cert"}]
    out = st._clean(nodes)
    assert "ingest-to-archive-events" in out and st.renamed == {"queue-tcp-addr4f2c1a-9000": "ingest-to-archive-events"}
    assert out["demo-writer"]["flows_to"][0]["target"] == "ingest-to-archive-events"
    assert "path-etc-app-settings-yaml" not in out and "path-etc-ssl-service-pem" in out
    assert [e["target"] for e in out["demo-writer"]["depends_on"]] == ["path-etc-ssl-service-pem"]


def test_answers_about_an_old_kit_id_follow_its_new_id(tmp_path, monkeypatch):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    real = st.node_docs

    def renamed_docs(cards_url=""):
        docs = real(cards_url)
        st.renamed = {"demo-old-writer-id": "demo-writer"}
        return docs
    monkeypatch.setattr(st, "node_docs", renamed_docs)
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-old-writer-id": "writer"}}))
    team.export_into(st, repo)
    assert _node(repo, "demo-writer") is None and any(e["target"] == "demo-postgres" for e in _node(repo, "writer")["flows_to"])


def test_a_bare_tcp_port_and_single_file_volumes_are_cleaned(tmp_path):
    st = _study(tmp_path)
    assert st._scrub_text("Docker API on the manager (tcp :2375).") == "Docker API on the manager."
    nodes = {"volume-var-run-docker-sock": {"id": "volume-var-run-docker-sock", "name": "/var/run/docker.sock", "kind": "storage",
                                            "depends_on": [], "flows_to": []},
             "path-dev-md0": {"id": "path-dev-md0", "name": "/dev/md0", "kind": "storage", "depends_on": [], "flows_to": []}}
    out = st._clean(nodes)
    assert "volume-var-run-docker-sock" not in out and "path-dev-md0" in out


def test_a_dropped_edge_stays_dropped_after_its_kit_node_is_merged(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer"},
                                                    "drop_edge": [{"node": "demo-writer", "field": "flows_to", "target": "demo-postgres"}]}))
    team.export_into(st, repo)
    assert not any(e["target"] == "demo-postgres" for e in _node(repo, "writer").get("flows_to") or [])


def test_runbook_base_fills_a_teams_own_node_and_says_so(tmp_path, monkeypatch):
    from sherlock_kit import links
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    base = "https://github.com/org/ops/tree/main/runbooks"
    (repo / "graph.config.json").write_text(json.dumps({"team": "demo", "site_graph": "https://example.org/graph.json", "runbook_base": base}))
    (repo / "systems" / "nodes" / "service" / "archiver.yaml").write_text(yaml.safe_dump(
        {"id": "archiver", "name": "archiver", "kind": "service", "runs_on": "demo-cluster", "summary": "Archives events."}))
    monkeypatch.setattr(links, "runbook_folders", lambda b: {"archiver": f"{b}/archiver"})
    r = team.export_into(st, repo)
    archiver = _node(repo, "archiver")
    assert archiver["runbook"] == f"{base}/archiver" and archiver["review"].startswith(team.ADDS + "runbook")
    assert r["runbooks_from_base"] == ["archiver"]
    assert team.export_into(st, repo)["runbooks_from_base"] == []


def test_a_link_someone_looked_for_is_not_suggested_again(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    (tmp_path / "repos" / "demo" / "README.md").write_text("# Demo\n\n## Restarting the reader\n\nRun it.\n")
    assert any(x["node"] == "demo-reader" and x["field"] == "runbook" for x in team.export_into(st, repo)["suggest_links"])
    (repo / team.CONFIG).write_text(yaml.safe_dump({"no_link": [{"node": "demo-reader", "field": "runbook"}]}))
    assert not any(x["node"] == "demo-reader" and x["field"] == "runbook" for x in team.export_into(st, repo)["suggest_links"])


def test_the_kits_note_lists_only_what_the_node_still_has(tmp_path):
    st, repo = _study(tmp_path), _team_repo(tmp_path)
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer"}}))
    team.export_into(st, repo)
    assert _node(repo, "writer")["review"].startswith(team.ADDS + "flows_to demo-postgres, repo")
    # A person removes the edge and records it, keeping the repo the kit added.
    path = repo / "systems" / "nodes" / "service" / "writer.yaml"
    writer = yaml.safe_load(path.read_text())
    writer["flows_to"] = []
    path.write_text(yaml.safe_dump(writer))
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer"},
                                                    "drop_edge": [{"node": "writer", "field": "flows_to", "target": "demo-postgres"}]}))
    team.export_into(st, repo)
    assert _node(repo, "writer")["review"].startswith(team.ADDS + "repo: keep what is right")
    # and once the repo goes too, the note goes
    writer = yaml.safe_load(path.read_text())
    writer.pop("repo")
    path.write_text(yaml.safe_dump(writer))
    (repo / team.CONFIG).write_text(yaml.safe_dump({"same": {"demo-writer": "writer"},
                                                    "drop_edge": [{"node": "writer", "field": "flows_to", "target": "demo-postgres"}]}))
    team.export_into(st, repo)
    review = _node(repo, "writer").get("review") or ""
    assert "flows_to demo-postgres" not in review


def test_a_renamed_target_stays_in_the_kits_note_under_its_new_id():
    note = team.ADDS + "depends_on old-db, flows_to gone: keep what is right, and so on."
    doc = {"depends_on": [{"target": "new-db"}], "flows_to": []}
    assert team._prune_adds([note], doc, {"old-db": "new-db"}) == [team.ADDS + "depends_on new-db: keep what is right, and so on."]
