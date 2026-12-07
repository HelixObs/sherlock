import json
import subprocess
from pathlib import Path

from sherlock_kit import graph
from sherlock_kit.engine import Study

COMPOSE = """services:
  writer:
    image: x/writer
    command: python -m app.writer
    environment:
      DB_HOST: postgres
      DB_PASSWORD: hunter2
    deploy: {}
  reader:
    image: x/reader
    command: python -m app.reader
"""

WRITER = """import os
import psycopg2

def main():
    conn = psycopg2.connect(host=os.getenv("DB_HOST"))
    conn.cursor().execute("insert into events values (1)")
"""

READER = """import requests

def main():
    requests.get("http://writer/events")
"""


def _repo(tmp: Path) -> Path:
    root = tmp / "repos" / "demo"
    (root / "app").mkdir(parents=True)
    (root / "app" / "__init__.py").write_text("")
    (root / "app" / "writer.py").write_text(WRITER)
    (root / "app" / "reader.py").write_text(READER)
    (root / "stack.yml").write_text(COMPOSE)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "x", "--allow-empty"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "y"], cwd=root, check=True)
    return root


def test_full_loop(tmp_path):
    _repo(tmp_path)
    st = Study(tmp_path / "work")
    st.init("org", "demo", ["demo"], [], None, tmp_path / "repos")

    t = st.next_task()
    assert t["type"] == "list_units"
    names = {d["name"]: d for d in t["context"]["deployables"]["demo"]}
    assert names["writer"]["evidence"] == "stack.yml#L2"
    assert st.s["deployables"]["demo"][0]["environment"]["DB_PASSWORD"] is None

    bad = st.submit(t["id"], {"units": [{"id": "Bad Id", "name": "w", "kind": "service", "summary": "s", "repo": "demo", "deployables": []}]})
    assert not bad["ok"]
    ok = st.submit(t["id"], {"units": [
        {"id": "demo-writer", "name": "writer", "kind": "service", "summary": "writes", "repo": "demo", "deployables": ["stack.yml#L2"]},
        {"id": "demo-reader", "name": "reader", "kind": "service", "summary": "reads", "repo": "demo", "deployables": ["stack.yml#L10"]},
    ]})
    assert ok["ok"], ok

    t = st.next_task()
    assert t["type"] == "service_card" and t["id"] == "service_card:demo-writer"
    assert t["context"]["reachable_files"] == ["app/__init__.py", "app/writer.py"]
    assert any(s["category"] == "postgres" for s in t["context"]["candidate_sites"])

    missing = st.submit(t["id"], {"service": "demo-writer", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "write", "resource": {"kind": "postgres", "name": "events", "database": "demo"}, "purpose": "p", "evidence": ["app/nope.py#L1"]}]})
    assert not missing["ok"] and "no such file" in missing["errors"][0]
    assert st.submit(t["id"], {"service": "demo-writer", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "write", "resource": {"kind": "postgres", "name": "events", "database": "demo"},
         "address": {"from": "env", "key": "DB_HOST"}, "purpose": "p", "evidence": ["app/writer.py#L6"]}]})["ok"]

    t = st.next_task()
    assert st.submit(t["id"], {"service": "demo-reader", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "call", "resource": {"kind": "http", "name": "demo-writer"}, "purpose": "p", "evidence": ["app/reader.py#L4"]}]})["ok"]

    t = st.next_task()
    assert t["type"] == "resolve_gaps" and t["context"]["gaps"]["no-reader:demo-postgres"]["gap"] == "no_reader"
    assert not st.submit(t["id"], {"resolutions": {"no-reader:nope": {"resolution": "ignore", "note": "x"}}})["ok"]
    assert st.submit(t["id"], {"resolutions": {"no-reader:demo-postgres": {"resolution": "ignore", "note": "final output"}}})["ok"]
    t = st.next_task()
    assert t["type"] == "placement"
    bad = st.submit(t["id"], {"nodes": [], "placements": [{"node": "demo-writer", "runs_on": "nowhere", "evidence": ["stack.yml#L2"]}]})
    assert not bad["ok"] and "not a node you listed" in bad["errors"][0]
    assert st.submit(t["id"], {"nodes": [{"id": "demo-cluster", "name": "c", "kind": "cluster", "summary": "s", "evidence": ["stack.yml#L8"]}],
                               "placements": [{"node": "demo-writer", "runs_on": "demo-cluster", "evidence": ["stack.yml#L8"]}]})["ok"]
    assert st.next_task()["type"] == "done"

    files = st.export(tmp_path / "out")
    nodes = graph.load_nodes(tmp_path / "out")
    assert {"demo-writer", "demo-reader", "demo-postgres", "demo-cluster"} <= set(nodes)
    assert nodes["demo-writer"]["runs_on"] == "demo-cluster"
    assert {"target": "demo-postgres", "what": "p"} in nodes["demo-writer"]["flows_to"]
    assert nodes["demo-reader"]["depends_on"][0]["target"] == "demo-writer"
    srcs = nodes["demo-writer"]["sources"]
    refs = [x["ref"] for x in srcs]
    assert len(refs) == len(set(refs)) and not any("#L" in r for r in refs)
    assert {"kind": "code", "ref": "https://github.com/org/demo/blob/HEAD/app/writer.py", "covers": ["flows_to"]} in srcs
    assert any(x["kind"] == "deploy-file" and x["ref"].endswith("/stack.yml") for x in srcs)
    assert not any(x["kind"] == "kit" for x in srcs)  # out is no clone: no link to the card to give
    subprocess.run(["git", "init", "-q", str(tmp_path / "team")], check=True)
    subprocess.run(["git", "-C", str(tmp_path / "team"), "remote", "add", "origin", "git@github.com:team-org/team-graph.git"], check=True)
    st.export(tmp_path / "team" / "code")
    srcs = graph.load_nodes(tmp_path / "team" / "code")["demo-writer"]["sources"]
    assert {"kind": "kit", "ref": "https://github.com/team-org/team-graph/blob/HEAD/code/systems/cards/services/demo-writer.yaml",
            "title": "Kit card", "covers": ["depends_on", "flows_to"]} in srcs
    assert all(x["ref"].startswith("https://") for x in srcs)
    assert len(files) == 6
    st.s["service_cards"]["demo-writer"]["summary"] = "talks to 10.1.2.3:5432"
    st.export(tmp_path / "out2")
    assert "10.1.2.3" not in (tmp_path / "out2/systems/cards/services/demo-writer.yaml").read_text()


def test_amend_answer_file_evidence_and_external_names(tmp_path):
    _repo(tmp_path)
    st = Study(tmp_path / "work")
    st.init("org", "demo", ["demo"], [], None, tmp_path / "repos")
    t = st.next_task()
    st.submit(t["id"], {"units": [
        {"id": "demo-reader", "name": "reader", "kind": "service", "summary": "r", "repo": "demo", "deployables": ["stack.yml#L10"]}]})
    t = st.next_task()
    wrong = st.submit(t["id"], {"service": "demo-reader", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "call", "resource": {"kind": "http", "name": "alert-api"}, "purpose": "p", "evidence": ["app/writer.py"]}]})
    assert wrong["ok"] and "no evidence file mentions" in wrong["warnings"][0]
    card = {"service": "demo-reader", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "call", "resource": {"kind": "http", "name": "alert-api /v1/events", "route": "/v1/events"},
         "purpose": "p", "evidence": ["app/reader.py"]}]}
    r = st.submit("service_card:demo-reader", card)
    assert r["ok"] and "warnings" not in r
    assert "ext-alert-api" in st.link()
    card["summary"] = "amended"
    assert st.submit("service_card:demo-reader", card)["ok"]
    assert st.s["service_cards"]["demo-reader"]["summary"] == "amended"
    st._add_question("q?", "x")
    assert st.answer("question:1", "yes")["ok"]


def test_instance_methods_resolve(tmp_path):
    from sherlock_kit import boundaries
    (tmp_path / "a.py").write_text("from lib.work import Work\nw = Work()\nw.deposit()\nwith Work() as x:\n    x.withdraw()\n")
    calls = {s["call"] for s in boundaries.scan(tmp_path, {"lib"})["sites"]}
    assert {"lib.work.Work.deposit", "lib.work.Work.withdraw"} <= calls


def test_paths_resolve_to_nfs_volumes(tmp_path):
    root = _repo(tmp_path)
    (root / "stack.yml").write_text(COMPOSE.replace("    command: python -m app.writer\n",
        "    command: python -m app.writer\n    volumes:\n      - archive:/data/site/raw\n") +
        "volumes:\n  archive:\n    driver: local\n    driver_opts:\n      type: nfs\n      o: addr=10.0.0.1,rw\n      device: \":/export/raw\"\n")
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "v"], cwd=root, check=True)
    st = Study(tmp_path / "work")
    st.init("org", "demo", ["demo"], [], None, tmp_path / "repos")
    t = st.next_task()
    st.submit(t["id"], {"units": [{"id": "demo-writer", "name": "w", "kind": "service", "summary": "s", "repo": "demo", "deployables": ["stack.yml#L2"]}]})
    t = st.next_task()
    assert st.submit(t["id"], {"service": "demo-writer", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "write", "resource": {"kind": "path", "name": "/data/<site>/raw/<date>/file.h5"}, "purpose": "p", "evidence": ["app/writer.py#L5"]}]})["ok"]
    nodes = st.link()
    assert "volume-archive" in nodes and nodes["volume-archive"]["kind"] == "storage"
    assert "10.0.0.1" not in json.dumps({k: v for k, v in nodes["volume-archive"].items() if not k.startswith("_")})
    assert not any(g.startswith("unresolved-path") for g in st.gaps())


def test_pipeline_configs_feed_queues_and_gaps_search_the_org(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    (root / "pipelines").mkdir()
    (root / "pipelines" / "heal.yaml").write_text(
        'name: "heal"\nschedule:\n  cronspec: "0 9 * * *"\npipeline:\n  steps:\n    - name: heal-step\n      work:\n        function: "app.heal"\n')
    (root / "app" / "reader.py").write_text("from lib import Work\n\ndef main():\n    w = Work.withdraw(pipeline=\"heal-step\")\n    q = Work.withdraw(pipeline=\"orphan\")\n")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "p"], cwd=root, check=True)
    st = Study(tmp_path / "work")
    st.init("org", "demo", ["demo"], [], None, tmp_path / "repos")
    monkeypatch.setattr(st, "org_search", lambda term, limit=15: ["other-repo scripts/feed.py"] if term == "orphan" else [])
    assert {s.get("queue") for s in st.s["scan"]["demo"]["sites"]} >= {"heal-step", "orphan"}
    t = st.next_task()
    st.submit(t["id"], {"units": [{"id": "demo-reader", "name": "r", "kind": "service", "summary": "s", "repo": "demo", "deployables": ["stack.yml#L10"]}]})
    t = st.next_task()
    q = lambda n: {"kind": "queue", "name": n, "database": "jobs"}
    assert st.submit(t["id"], {"service": "demo-reader", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "read", "resource": q("heal-step"), "purpose": "p", "evidence": ["app/reader.py#L4"]},
        {"direction": "read", "resource": q("orphan"), "purpose": "p", "evidence": ["app/reader.py#L5"]}]})["ok"]
    nodes = st.link()
    assert "pipeline-heal" in nodes and nodes["queue-heal-step"]["part_of"] == "ext-jobs"
    t = st.next_task()
    assert t["id"] == "resolve_gaps:all"
    g = t["context"]["gaps"]["no-writer:queue-orphan"]
    assert g["org_search"]["outside_study"] == ["other-repo scripts/feed.py"]
    assert st.submit(t["id"], {"resolutions": {"no-writer:queue-orphan": {"resolution": "manual", "note": "operators deposit by hand"}}})["ok"]
    assert "filled manually" in st.link()["queue-orphan"]["summary"]


def test_crontab_jobs_and_the_scripts_they_run(tmp_path):
    root = _repo(tmp_path)
    (root / "db").mkdir()
    (root / "db" / "crontab").write_text("SHELL=/bin/bash\n# nightly\n0 0 * * * bash /backups/backup_rotated.sh >> /proc/1/fd/1 2>&1\n")
    (root / "db" / "backup_rotated.sh").write_text("mysqldump --all-databases > /dump/x.sql\n")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c"], cwd=root, check=True)
    st = Study(tmp_path / "work")
    st.init("org", "demo", ["demo"], [], None, tmp_path / "repos")
    cron = [d for d in st.s["deployables"]["demo"] if d["kind"] == "cron"]
    assert cron == [{"kind": "cron", "name": "backup_rotated", "file": "db/crontab", "schedule": "0 0 * * *",
                     "command": "bash /backups/backup_rotated.sh >> /proc/1/fd/1 2>&1", "evidence": "db/crontab#L3"}]
    t = st.next_task()
    st.submit(t["id"], {"units": [{"id": "demo-backup", "name": "backup", "kind": "cron", "summary": "s", "repo": "demo",
                                   "deployables": ["db/crontab#L3"]}]})
    assert "db/backup_rotated.sh" in st.next_task()["context"]["reachable_files"]


def test_obsolete_units_drop_out(tmp_path):
    _repo(tmp_path)
    st = Study(tmp_path / "work")
    st.init("org", "demo", ["demo"], [], None, tmp_path / "repos")
    t = st.next_task()
    st.submit(t["id"], {"units": [
        {"id": "demo-writer", "name": "w", "kind": "service", "summary": "s", "repo": "demo", "deployables": ["stack.yml"]},
        {"id": "demo-old", "name": "o", "kind": "service", "summary": "s", "repo": "demo", "deployables": ["stack.yml"],
         "status": "obsolete", "status_note": "README says replaced"}]})
    assert st.next_task()["id"] == "service_card:demo-writer"
    st.submit("service_card:demo-writer", {"service": "demo-writer", "summary": "s", "repo": "demo", "commit": "c", "boundaries": []})
    assert st.next_task()["type"] != "service_card"
    assert st.retire("demo-writer", "user: replaced by cron backup")["ok"]
    assert "demo-writer" not in st.link() and "demo-old" not in st.link()


def test_join_merges_and_overlaps(tmp_path):
    from sherlock_kit.engine import Joined
    _repo(tmp_path)
    studies = []
    for name, res in [("a", {"kind": "queue", "name": "tcp://10.1.1.1:9002"}), ("b", {"kind": "queue", "name": "tcp://node8:9002"})]:
        st = Study(tmp_path / name)
        st.init("org", "demo", ["demo"], [], None, tmp_path / "repos")
        st.next_task()
        st.submit("list_units:units", {"units": [{"id": f"demo-{name}", "name": name, "kind": "service", "summary": "s",
                                                  "repo": "demo", "deployables": ["stack.yml"]}]})
        st.next_task()
        st.submit(f"service_card:demo-{name}", {"service": f"demo-{name}", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
            {"direction": "write" if name == "a" else "read", "resource": res, "purpose": "p", "evidence": ["app/writer.py"]}]})
        studies.append(tmp_path / name)
    j = Joined(studies)
    ov = j.overlaps()
    assert len(ov) == 1 and "same port 9002" in ov[0]["why"] and "10.1.1.1" not in json.dumps(ov)
    a, b = ov[0]["a"], ov[0]["b"]
    merged = Joined(studies, {a: b}).link()
    assert a not in merged
    writer = "demo-a"
    assert any(e["target"] == b for e in merged[writer]["flows_to"])


def test_join_links_calls_to_the_serving_unit_by_route(tmp_path):
    from sherlock_kit.engine import Joined
    _repo(tmp_path)
    studies = []
    for name, boundary in [
        ("a", {"direction": "serve", "resource": {"kind": "http", "name": "demo-writer", "route": "/events/*"},
               "purpose": "p", "evidence": ["app/writer.py#L5"]}),
        ("b", {"direction": "call", "resource": {"kind": "http", "name": "event-store", "route": "POST /proxy/events/get_event_dataset/"},
               "purpose": "p", "evidence": ["app/reader.py#L4"]}),
    ]:
        st = Study(tmp_path / name)
        st.init("org", name, ["demo"], [], None, tmp_path / "repos")
        unit = "demo-writer" if name == "a" else "demo-reader"
        t = st.next_task()
        st.submit(t["id"], {"units": [{"id": unit, "name": unit, "kind": "service", "summary": "s", "repo": "demo",
                                       "deployables": ["stack.yml#L2" if name == "a" else "stack.yml#L10"]}]})
        t = st.next_task()
        assert st.submit(t["id"], {"service": unit, "summary": "s", "repo": "demo", "commit": "c", "boundaries": [boundary]})["ok"]
        studies.append(tmp_path / name)
    assert "ext-event-store" in Study(tmp_path / "b").link()
    nodes = Joined(studies).link()
    assert nodes["demo-reader"]["depends_on"][0]["target"] == "demo-writer"


def test_relays_draw_sender_to_final_receiver(tmp_path):
    _repo(tmp_path)
    st = Study(tmp_path / "work")
    st.init("org", "demo", ["demo"], [], None, tmp_path / "repos")
    t = st.next_task()
    st.submit(t["id"], {"units": [
        {"id": "demo-writer", "name": "a", "kind": "operation", "summary": "s", "repo": "demo", "deployables": ["stack.yml#L2"]},
        {"id": "demo-reader", "name": "b", "kind": "operation", "summary": "s", "repo": "demo", "deployables": ["stack.yml#L10"]},
        {"id": "demo-router", "name": "r", "kind": "service", "summary": "s", "repo": "demo", "deployables": ["stack.yml#L2"]}]})
    q = lambda n: {"kind": "queue", "name": n}
    cards = {
        "demo-writer": [{"direction": "write", "resource": q("ipc://x-a"), "purpose": "p", "evidence": ["app/writer.py#L5"]}],
        "demo-reader": [{"direction": "read", "resource": q("ipc://x-b"), "purpose": "p", "evidence": ["app/reader.py#L4"]}],
        "demo-router": [{"direction": "read", "resource": q("ipc://x-a"), "relays_to": "ipc://x-b", "purpose": "p", "evidence": ["app/writer.py#L5"]},
                        {"direction": "write", "resource": q("ipc://x-b"), "purpose": "p", "evidence": ["app/writer.py#L5"]}],
    }
    while (t := st.next_task())["type"] == "service_card":
        u = t["context"]["unit"]["id"]
        assert st.submit(t["id"], {"service": u, "summary": "s", "repo": "demo", "commit": "c", "boundaries": cards[u]})["ok"]
    nodes = st.link()
    assert any(e["target"] == "demo-reader" and "via r" in e["what"] for e in nodes["demo-writer"]["flows_to"])


def test_first_sentence():
    from sherlock_kit.engine import _first_sentence
    assert _first_sentence("Deposits work per site. Then checks the bucket.") == "Deposits work per site."
    assert _first_sentence("no stop here") == "no stop here"
    assert _first_sentence("x " * 200).endswith("…")


def test_a_coarse_path_covers_mounts_below_its_placeholder():
    m = Study._seg_match
    assert m("/data/site-a/raw", "/data/site-a/<datatype>")
    assert m("/data/site-a/raw/2026", "/data/site-a/<datatype>")
    assert not m("/data/site-a/raw", "/data/site-a")
    assert not m("/data/site-b/raw", "/data/site-a/<datatype>")


def test_route_group_operations_fold_into_their_server(tmp_path):
    from sherlock_kit.engine import Joined
    _repo(tmp_path)
    a = Study(tmp_path / "a")
    a.init("org", "a", ["demo"], [], None, tmp_path / "repos")
    a.submit(a.next_task()["id"], {"units": [
        {"id": "web", "name": "web", "kind": "service", "summary": "s", "repo": "demo", "deployables": ["stack.yml#L2"]},
        {"id": "web-events", "name": "events", "kind": "operation", "summary": "s", "repo": "demo", "deployables": [], "part_of": "web"}]})
    cards = {"web": [], "web-events": [{"direction": "serve", "resource": {"kind": "http", "name": "web", "route": "/events/*"},
                                        "purpose": "p", "evidence": ["app/writer.py"]}]}
    for _ in cards:
        t = a.next_task()
        uid = t["id"].split(":", 1)[1]
        assert a.submit(t["id"], {"service": uid, "summary": "s", "repo": "demo", "commit": "c", "boundaries": cards[uid]})["ok"]
    b = Study(tmp_path / "b")
    b.init("org", "b", ["demo"], [], None, tmp_path / "repos")
    b.submit(b.next_task()["id"], {"units": [{"id": "caller", "name": "caller", "kind": "service", "summary": "s", "repo": "demo",
                                              "deployables": ["stack.yml#L10"]}]})
    assert b.submit(b.next_task()["id"], {"service": "caller", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "call", "resource": {"kind": "http", "name": "event-store", "route": "/events/get_event/"},
         "purpose": "Gets an event", "evidence": ["app/reader.py"]}]})["ok"]
    nodes = Joined([tmp_path / "a", tmp_path / "b"]).link()
    assert "web-events" not in nodes
    edge = nodes["caller"]["depends_on"][0]
    assert edge["target"] == "web" and "/events/get_event/" in edge["why"]


def test_words_on_most_names_say_nothing_about_which_node_is_which():
    names = ["acme-deleter-north", "acme-deleter-south", "acme-registrar", "acme-archiver", "acme-event-api",
             "acme-ingest", "acme-alerts", "scheduler", "results-db", "acme-stager"]
    nodes = [{"id": n, "kind": "service"} for n in names]
    assert graph.common_words(nodes) == {"acme"}
    assert graph.common_words(nodes[:3]) == set()
    key = {n: {"id": n, "kind": "service"} for n in ("registrar", "archiver", "ingest")}
    assert graph.auto_aliases(key, {n["id"]: n for n in nodes})["acme-registrar"] == "registrar"


def test_every_queue_host_is_a_node():
    nodes = {
        "queue-a": {"id": "queue-a", "name": "a", "kind": "queue", "part_of": "ext-broker", "_evidence": {"touched-by": ["demo/app/x.py#L3"]}},
        "queue-b": {"id": "queue-b", "name": "b", "kind": "queue", "part_of": "ext-broker", "_evidence": {}},
        "queue-c": {"id": "queue-c", "name": "c", "kind": "queue", "part_of": "ext-zeromq", "_evidence": {}},
        "queue-d": {"id": "queue-d", "name": "d", "kind": "queue", "part_of": "web", "_evidence": {}},
        "web": {"id": "web", "name": "web", "kind": "service", "_evidence": {}},
    }
    out = Study._close_hosts(nodes)
    assert out["ext-broker"]["kind"] == "external" and out["ext-broker"]["_evidence"]["hosts"] == ["demo/app/x.py#L3"]
    assert "part_of" not in out["queue-c"] and "ext-zeromq" not in out
    assert out["queue-d"]["part_of"] == "web"
    assert all(n.get("part_of") in out for n in out.values() if n.get("part_of"))


def test_an_address_from_a_setting_nothing_sets_is_a_question(tmp_path):
    root = _repo(tmp_path)
    (root / "app" / "reader.py").write_text(
        'import os\nimport requests\n\ndef main():\n    requests.get(os.environ["WRITER_URL"] + "/events")\n'
        '    requests.get(os.getenv("STORE_URL", "http://store"))\n')
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "env"], cwd=root, check=True)
    st = Study(tmp_path / "work")
    st.init("org", "demo", ["demo"], [], None, tmp_path / "repos")
    st.submit(st.next_task()["id"], {"units": [
        {"id": "demo-writer", "name": "writer", "kind": "service", "summary": "w", "repo": "demo", "deployables": ["stack.yml#L2"]},
        {"id": "demo-reader", "name": "reader", "kind": "service", "summary": "r", "repo": "demo", "deployables": ["stack.yml#L10"]}]})
    env = lambda key: {"from": "env", "key": key}
    assert st.submit(st.next_task()["id"], {"service": "demo-writer", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "write", "resource": {"kind": "postgres", "name": "events", "database": "demo"}, "address": env("DB_HOST"),
         "purpose": "p", "evidence": ["app/writer.py#L6"]}]})["ok"]
    assert st.submit(st.next_task()["id"], {"service": "demo-reader", "summary": "s", "repo": "demo", "commit": "c", "boundaries": [
        {"direction": "call", "resource": {"kind": "http", "name": "demo-writer"}, "address": env("WRITER_URL"),
         "purpose": "p", "evidence": ["app/reader.py#L5"]},
        {"direction": "call", "resource": {"kind": "http", "name": "store"}, "address": env("STORE_URL"),
         "purpose": "p", "evidence": ["app/reader.py#L6"]},
        {"direction": "read", "resource": {"kind": "redis", "name": "cache"}, "address": {"from": "config", "key": "cache.host"},
         "purpose": "p", "evidence": ["app/reader.py#L5"]}]})["ok"]
    gaps = {g: v for g, v in st.gaps().items() if v["gap"] == "unset_address"}
    # DB_HOST is set in stack.yml; STORE_URL has a default in the code; the other two are set nowhere
    assert set(gaps) == {"unset-address:demo-reader:demo-writer", "unset-address:demo-reader:cache-redis"}
    assert "environment variable WRITER_URL" in gaps["unset-address:demo-reader:demo-writer"]["question"]
    (root / "deploy").mkdir()
    (root / "deploy" / "reader.env").write_text("WRITER_URL=http://writer\n")
    (root / "config.yaml").write_text("db:\n  host: x\n")  # host, but not under cache
    st = Study(tmp_path / "work")
    assert {g for g, v in st.gaps().items() if v["gap"] == "unset_address"} == {"unset-address:demo-reader:cache-redis"}
    (root / "config.yaml").write_text("cache:\n  host: x\n")
    st = Study(tmp_path / "work")
    assert not [g for g, v in st.gaps().items() if v["gap"] == "unset_address"]
