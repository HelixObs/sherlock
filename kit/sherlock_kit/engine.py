"""The study loop: the kit holds the state, decides the next task, validates what comes back,
links cards into a graph and turns what is missing into further tasks."""

from __future__ import annotations

import json
import os
import re
import subprocess
from importlib import resources
from pathlib import Path

from pydantic import ValidationError

from sherlock_kit import boundaries, deployables, reach
from sherlock_kit.cards import GapBatch, GapResolution, LibraryCard, PlacementCard, ServiceCard, UnitList

STATE = ".sherlock-kit/state.json"
GAP_BATCH = 25
SEARCHES_PER_BATCH = 8
DB_KINDS = {"postgres", "mongo", "mysql", "sqlite", "redis"}
_NOT_LIBRARY_CALLS = {"get", "items", "keys", "values", "append", "extend", "format", "split", "strip", "lower", "upper",
                      "replace", "startswith", "endswith", "isdigit", "strftime", "isoformat", "join", "pop", "update",
                      "copy", "info", "debug", "warning", "error", "exception", "critical", "encode", "decode"}
EXPLORER_KIND = {**{k: "database" for k in DB_KINDS}, "queue": "queue", "s3": "storage", "object-store": "storage", "path": "storage",
                 "smtp": "external", "slack": "external", "other": "external"}


def _prompt(name: str) -> str:
    return resources.files("sherlock_kit").joinpath(f"prompts/{name}.md").read_text()


def _mask_ips(s: str) -> str:
    """Replace IP addresses with a short stable hash, so ids join across studies without
    carrying the address."""
    import hashlib
    return re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", lambda m: "addr" + hashlib.sha1(m.group().encode()).hexdigest()[:6], s)


def _route_of(res: dict) -> str | None:
    if res.get("route"):
        return res["route"]
    name = res.get("name") or ""
    return name.split(" ", 1)[1] if " " in name.strip() else (name if name.startswith("/") else None)


def _route_segments(route: str | None) -> list[str]:
    if not route:
        return []
    route = re.sub(r"^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+", "", route.strip(), flags=re.I)
    route = re.sub(r"^[a-z]+://[^/]+", "", route.split("?")[0].strip())
    route = re.sub(r"^:\d+", "", route)
    out = []
    for seg in route.strip("/").split("/"):
        if not seg:
            continue
        out.append("*" if seg == "*" else "{}" if re.fullmatch(r"[{<].*[}>]|:\w+|\d+", seg) else seg.lower())
    return out


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60].strip("-")


# Prefixes a site's services are deployed under but called without, or the other way round
# (`<prefix>-results` called as `results`): comma-separated in SHERLOCK_KIT_SERVICE_PREFIXES.
_SERVICE_PREFIXES = [p.strip().lower() for p in os.environ.get("SHERLOCK_KIT_SERVICE_PREFIXES", "").split(",") if p.strip()]
# Messaging libraries with no broker: a queue over one has no host to belong to.
_BROKERLESS = {"zeromq", "zmq", "nanomsg", "nng", "ipc", "tcp", "socket", "sockets"}
_DEPLOY_FILE = re.compile(r"(/[^/]*(compose|stack)[^/]*\.ya?ml|/Dockerfile[^/]*|\.service|/stacks?/[^/]+\.ya?ml|/k8s/.*\.ya?ml)$")


def _first_sentence(text: str, limit: int = 240) -> str:
    m = re.match(r"(.+?[.;])(\s|$)", text.strip())
    s = m.group(1) if m else text.strip()
    return s if len(s) <= limit else s[:limit].rsplit(" ", 1)[0] + "…"


def _github_folder_url(folder: Path) -> str | None:
    """https://github.com/OWNER/REPO/blob/HEAD/<path> for a folder in a clone of a GitHub repo."""
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    git = lambda *a: subprocess.run(["git", "-C", str(folder), *a], capture_output=True, text=True)
    top, remote = git("rev-parse", "--show-toplevel"), git("remote", "get-url", "origin")
    m = re.search(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", remote.stdout.strip())
    if top.returncode or not m:
        return None
    rel = folder.relative_to(Path(top.stdout.strip()).resolve()).as_posix()
    return f"https://github.com/{m.group(1)}/{m.group(2)}/blob/HEAD" + ("" if rel == "." else f"/{rel}")


class Study:
    def __init__(self, workdir: Path):
        self.workdir = Path(workdir)
        self.path = self.workdir / STATE
        self.s = json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.s, indent=1))

    # ---- setup -------------------------------------------------------------------------

    def init(self, org: str, subsystem: str, repos: list[str], libraries: list[str], into: str | None,
             checkouts: Path, triage: dict | None = None, deploy_repos: list[str] | None = None,
             search_exclude: list[str] | None = None, library_cards_from: list[str] | None = None):
        checkouts.mkdir(parents=True, exist_ok=True)
        if triage and not libraries:
            uses = {u for r in triage["repos"] if r["name"] in repos for u in r.get("uses", [])}
            libraries = sorted(uses - set(repos))
        self.s = {"org": org, "subsystem": subsystem, "into": into, "repos": {}, "deployables": {}, "scan": {},
                  "modules": {}, "units": None, "library_cards": {}, "service_cards": {}, "gaps": {},
                  "questions": [], "issued": {}, "placement": None, "search_exclude": search_exclude or []}
        deploy_repos = [d for d in deploy_repos or [] if d not in repos]
        for name, role in [(r, "subsystem") for r in repos] + [(l, "library") for l in libraries] + [(d, "deploy") for d in deploy_repos]:
            path = checkouts / name
            if not path.exists():
                subprocess.run(["gh", "repo", "clone", f"{org}/{name}", str(path), "--", "--depth", "1", "-q"], check=True)
            commit = subprocess.run(["git", "-C", str(path), "rev-parse", "--short=12", "HEAD"],
                                    capture_output=True, text=True, check=True).stdout.strip()
            self.s["repos"][name] = {"path": str(path), "commit": commit, "role": role}
            self.s["modules"][name] = sorted(deployables.python_modules(path))
        self.s["images"] = {name: sorted(deployables.ci_images(Path(r["path"]))) for name, r in self.s["repos"].items()
                            if r["role"] == "subsystem"}
        for other in library_cards_from or []:
            st = Study(Path(other)).s
            for lib, card in st.get("library_cards", {}).items():
                mine = self.s["repos"].get(lib)
                if mine and mine["role"] == "library" and st["repos"].get(lib, {}).get("commit") == mine["commit"]:
                    self.s["library_cards"].setdefault(lib, card)
                    self.s.setdefault("library_cards_reused", {})[lib] = str(other)
        internal = {m for ms in self.s["modules"].values() for m in ms}
        for name, r in self.s["repos"].items():
            root = Path(r["path"])
            if r["role"] in ("subsystem", "deploy"):
                self.s["deployables"][name] = deployables.find(root)
            self.s["scan"][name] = boundaries.scan(root, internal)
        self.save()

    def org_search(self, term: str, limit: int = 15) -> list[str]:
        """Org-wide GitHub code search, cached in the study state. Returns 'repo path' strings."""
        cache = self.s.setdefault("org_search", {})
        if term in cache:
            return cache[term]
        r = subprocess.run(["gh", "search", "code", term, "--owner", self.s["org"], "--limit", str(limit),
                            "--json", "repository,path", "--jq", r'.[] | "\(.repository.nameWithOwner) \(.path)"'],
                           capture_output=True, text=True)
        skip = set(self.s.get("search_exclude", []))
        hits = [l.split("/", 1)[-1] for l in r.stdout.splitlines() if l.strip()] if r.returncode == 0 else []
        cache[term] = [h for h in hits if h.split()[0] not in skip]
        self.save()
        return cache[term]

    def repo_of_module(self, module: str) -> str | None:
        top = module.split(".")[0]
        return next((r for r, ms in self.s["modules"].items() if top in ms), None)

    # ---- tasks -------------------------------------------------------------------------

    def next_task(self) -> dict:
        s = self.s
        if s["units"] is None:
            return self._issue("list_units", "units", self._ctx_units())
        for lib in self._library_order():
            if lib not in s["library_cards"]:
                return self._issue("library_card", lib, self._ctx_library(lib))
        for u in self.active_units().values():
            if u["id"] not in s["service_cards"]:
                return self._issue("service_card", u["id"], self._ctx_service(u))
        open_gaps = {gid: g for gid, g in self.gaps().items() if gid not in s["gaps"]}
        if open_gaps:
            batch = dict(list(open_gaps.items())[:GAP_BATCH])
            searched = 0
            for g in batch.values():
                term = g.get("search")
                if term and searched < SEARCHES_PER_BATCH:
                    searched += 1
                    hits = self.org_search(term)
                    g["org_search"] = {"term": term, "hits": hits,
                                       "outside_study": [h for h in hits if h.split()[0] not in s["repos"]]}
            return self._issue("resolve_gaps", "all", {"gaps": batch, "more_after_this": len(open_gaps) - len(batch)})
        if s.get("placement") is None:
            return self._issue("placement", "all", self._ctx_placement())
        pending = [q for q in s["questions"] if not q.get("answer")]
        if pending:
            return {"type": "ask_human", "id": f"question:{pending[0]['id']}", "question": pending[0]["question"],
                    "instructions": "Ask the user this question in your own words, then call answer with their reply."}
        return {"type": "done", "id": "done", "instructions": "No gaps a task can close. Run export to write the graph."}

    def _issue(self, kind: str, subject: str, context: dict) -> dict:
        tid = f"{kind}:{subject}"
        task = {"type": kind, "id": tid, "instructions": _prompt(kind), "context": context}
        self.s["issued"][tid] = {"type": kind, "subject": subject}
        self.save()
        return task

    def _deployed_elsewhere(self) -> dict[str, list[dict]]:
        """Compose services in deploy repos whose image one of the subsystem repos builds."""
        owner = {img: repo for repo, imgs in self.s.get("images", {}).items() for img in imgs}
        out: dict[str, list[dict]] = {}
        for repo, v in self.s["repos"].items():
            if v["role"] != "deploy":
                continue
            for d in self.s["deployables"].get(repo, []):
                base = deployables.image_base(d.get("image"))
                if base in owner:
                    out.setdefault(repo, []).append({**d, "evidence": f"{repo}/{d['evidence']}", "image_from": owner[base]})
        return out

    def _ctx_units(self) -> dict:
        deps = {}
        for repo, ds in self.s["deployables"].items():
            if self.s["repos"][repo]["role"] != "subsystem":
                continue
            deps[repo] = [{k: v for k, v in d.items() if k in ("kind", "name", "file", "command", "evidence", "image", "deploy_section", "network_mode", "schedule", "deposits_to") and v}
                          for d in ds]
        elsewhere = {r: [{k: v for k, v in d.items() if k in ("kind", "name", "file", "command", "evidence", "image", "image_from", "deploy_section", "network_mode") and v}
                         for d in ds] for r, ds in self._deployed_elsewhere().items()}
        return {"subsystem": self.s["subsystem"],
                "repos": {r: {"commit": v["commit"], "checkout": v["path"]} for r, v in self.s["repos"].items() if v["role"] == "subsystem"},
                "deployables": deps, "deployed_from_deploy_repos": elsewhere,
                "images_built": self.s.get("images", {})}

    def _called(self, lib: str) -> dict[str, dict]:
        """Functions of `lib` that the subsystem's code calls: the call count and up to 5 sites."""
        mods = set(self.s["modules"][lib])
        out: dict[str, dict] = {}
        for repo, r in self.s["repos"].items():
            if repo == lib:
                continue
            for site in self.s["scan"][repo]["sites"]:
                if site["category"] == "internal-call" and site["call"].split(".")[0] in mods \
                        and site["call"].split(".")[-1] not in _NOT_LIBRARY_CALLS:
                    c = out.setdefault(site["call"], {"calls": 0, "sites": []})
                    c["calls"] += 1
                    if len(c["sites"]) < 5:
                        c["sites"].append(f"{repo}/{site['evidence']}")
        return dict(sorted(out.items()))

    def _library_order(self) -> list[str]:
        libs = [r for r, v in self.s["repos"].items() if v["role"] == "library" and self._called(r)]
        uses = {l: {self.repo_of_module(x["call"]) for x in self.s["scan"][l]["sites"] if x["category"] == "internal-call"} - {l, None}
                for l in libs}
        order, left = [], set(libs)
        while left:
            ready = sorted(l for l in left if not (uses[l] & left)) or sorted(left)
            order.append(ready[0])
            left.remove(ready[0])
        return order

    @staticmethod
    def _compact(sites: list[dict]) -> list[dict]:
        out, by_call = [], {}
        for x in sites:
            if x["category"] == "internal-import":
                continue
            if x["category"] in ("internal-call", "db-method", "path-method"):
                k = (x["category"], x["call"])
                if k in by_call:
                    by_call[k]["more"] = by_call[k].get("more", 0) + 1
                    continue
                by_call[k] = dict(x)
                out.append(by_call[k])
            else:
                out.append(x)
        return out

    def _lib_sites(self, lib: str, called: dict) -> list[dict]:
        """Boundary sites in the library's packages that the subsystem actually imports."""
        root = Path(self.s["repos"][lib]["path"])
        pkgs = deployables.python_modules(root)
        used = {c.split(".")[0] for c in called}
        dirs = [str(pkgs[p].relative_to(root)) for p in used if p in pkgs]
        if not dirs:
            return self.s["scan"][lib]["sites"]
        return [x for x in self.s["scan"][lib]["sites"] if any(x["evidence"].startswith(d + "/") for d in dirs)]

    def _ctx_library(self, lib: str) -> dict:
        called = self._called(lib)
        return {"library": lib, "commit": self.s["repos"][lib]["commit"], "checkout": self.s["repos"][lib]["path"],
                "functions_called": called,
                "candidate_sites": self._compact(self._lib_sites(lib, called)),
                "env_reads": self.s["scan"][lib]["env_reads"],
                "cards_available": sorted(self.s["library_cards"])}

    def _ctx_placement(self) -> dict:
        units = []
        deploy = {r: v for r, v in self.s["repos"].items() if v["role"] == "deploy"}
        for u in self.s["units"]:
            ds = self._deployables_of(u)
            copies = [dict(repo=r, **{k: d.get(k) for k in ("name", "file", "evidence", "constraints", "replicas", "global")})
                      for r in deploy for d in self.s["deployables"].get(r, [])
                      if d["kind"] == "compose" and any(d["name"] == x["name"] and Path(d["file"]).name == Path(x["file"]).name for x in ds)]
            units.append({"unit": u["id"], "kind": u["kind"], "part_of": u.get("part_of"), "instances": u.get("instances"),
                          "deployables": [{k: d.get(k) for k in ("name", "file", "evidence", "constraints", "replicas", "global", "deploy_section", "network_mode")} for d in ds],
                          "copies_in_deploy_repos": copies})
        resources = [n for n in self.link().values() if n["kind"] in ("database", "queue", "storage")]
        readmes = {r: [str(p.relative_to(v["path"])) for p in Path(v["path"]).rglob("README*")
                       if not set(p.relative_to(v["path"]).parts) & deployables.SKIP_DIRS][:40] for r, v in deploy.items()}
        return {"subsystem": self.s["subsystem"], "units": units,
                "resource_nodes": [{"id": n["id"], "kind": n["kind"], "summary": n["summary"]} for n in resources],
                "deploy_repos": {r: {"checkout": v["path"], "commit": v["commit"], "readmes": readmes[r]} for r, v in deploy.items()},
                "existing_nodes": sorted(self.s.get("placement_nodes", {}))}

    def _deployables_of(self, unit: dict) -> list[dict]:
        refs = set(unit["deployables"])
        own = [d for d in self.s["deployables"].get(unit["repo"], []) if d["evidence"] in refs]
        other = [d for ds in self._deployed_elsewhere().values() for d in ds if d["evidence"] in refs]
        return own + other

    def _ctx_service(self, unit: dict) -> dict:
        repo = unit["repo"]
        root = Path(self.s["repos"][repo]["path"])
        ds = self._deployables_of(unit)
        scripts = {d["name"]: d["command"] for d in self.s["deployables"].get(repo, []) if d["kind"] == "console_script"}
        entry, hints = [], []
        commands = [d.get("command") for d in ds] + [unit.get("command")] + \
            [r for r in unit["deployables"] if "#" not in r and not r.endswith((".yaml", ".yml", ".json", ".toml")) and (root / r).is_file()]
        shell = reach.shell_commands(root, self._scripts_run(root, commands))
        if unit["kind"] == "operation":
            camel = "".join(w.capitalize() for w in re.split(r"[-_\s]+", unit["id"]) if w)
            entry = reach.class_module(root, [unit["name"], camel])
        for d in [] if entry else [{"command": c} for c in commands + shell]:
            mods = reach.entry_modules(root, d.get("command"), scripts)
            script_mods = {scripts[w].split(":")[0] for w in scripts}
            if mods and set(mods) <= script_mods:
                narrowed = reach.subcommand_entry(root, mods, d.get("command"))
                mods = narrowed or mods
            entry += mods
        entry = list(dict.fromkeys(entry))
        if not entry:
            camel = "".join(w.capitalize() for w in re.split(r"[-_\s]+", unit["name"]) if w)
            cmds = [d.get("command") for d in ds] + [unit.get("command"), unit["name"], camel]
            hints = reach.command_hints(root, cmds)
            entry = [h["module"] for h in hints if h.get("module")]
        files = reach.reachable(root, entry) if entry else set()
        if unit["kind"] != "operation" or not files:
            files |= self._scripts_run(root, commands + shell)
        if files and unit["kind"] in ("service", "web-app"):
            pkgs = {f.split("/")[0] for f in files}
            routed = {x["evidence"].split("#")[0] for x in self.s["scan"][repo]["sites"] if x["category"] == "http-route"}
            extra = {f for f in routed - files if f.split("/")[0] in pkgs}
            if extra:
                idx = {str(v.relative_to(root)): k for k, v in reach.module_index(root).items()}
                files |= reach.reachable(root, [idx[f] for f in extra if f in idx]) | extra
        sites = [x for x in self.s["scan"][repo]["sites"] if not files or x["evidence"].split("#")[0] in files]
        env = [e for e in self.s["scan"][repo]["env_reads"] if not files or e["evidence"].split("#")[0] in files]
        return {"unit": unit, "commit": self.s["repos"][repo]["commit"], "checkout": str(root),
                "deployables": ds, "entry_modules": entry, "entry_hints": hints, "reachable_files": sorted(files),
                "candidate_sites": self._compact(sites), "env_reads": env,
                "library_effects": self._library_effects(sites)}

    @staticmethod
    def _scripts_run(root: Path, commands: list) -> set[str]:
        """Repo files a command names (a shell or Python script), found by name when the
        command uses its path inside a container."""
        out = set()
        names = {w.rsplit("/", 1)[-1] for c in commands if isinstance(c, str)
                 for w in re.split(r"[\s;&|'\"]+", c) if re.search(r"\.(sh|bash|py|pl|rb)$", w)}
        if not names:
            return out
        for p in deployables.walk(root):
            if p.name in names:
                out.add(str(p.relative_to(root)))
        return out

    def _library_effects(self, sites: list[dict]) -> dict[str, list]:
        out = {}
        calls = {x["call"] for x in sites if x["category"] == "internal-call"}
        for lib, card in self.s["library_cards"].items():
            for fn in card["functions"]:
                hit = [c for c in calls if c == fn["name"] or c.endswith("." + fn["name"].split(".")[-1]) and c.split(".")[0] in self.s["modules"][lib]]
                if hit:
                    out[fn["name"]] = {"called_as": sorted(hit)[:3], "effects": fn["effects"], "address": fn.get("address"),
                                       "note": "when the caller passes no address, the address above (including any default it names) applies"}
        return out

    # ---- submit ------------------------------------------------------------------------

    def _resolve(self, ref: str, repo: str) -> tuple[str, str, int]:
        """(repo, path, line) for 'path#L12' in `repo`, or '<other repo>/path#L12'."""
        path, _, line = ref.partition("#L")
        n = int(m.group()) if (m := re.match(r"\d+", line)) else 0
        if (Path(self.s["repos"][repo]["path"]) / path).is_file():
            return repo, path, n
        first, _, rest = path.partition("/")
        if first in self.s["repos"] and rest:
            return first, rest, n
        return repo, path, n

    @staticmethod
    def _claim_words(*parts) -> set[str]:
        words = set()
        for p in parts:
            if not p:
                continue
            for w in re.split(r"[^A-Za-z0-9_]+", str(p)):
                if len(w) >= 3 and not w.isdigit():
                    words.add(w.lower())
        return words

    def _check_evidence(self, refs: list[str], repo: str) -> list[str]:
        bad = []
        for ref in refs:
            r, p, _ = self._resolve(ref, repo)
            if not (Path(self.s["repos"][r]["path"]) / p).is_file():
                bad.append(f"{ref}: no such file in {r}")
        return bad

    def _unmentioned(self, card: ServiceCard, repo: str) -> list[str]:
        """Warnings, not errors: boundaries none of whose evidence files mention the resource."""
        out = []
        for b in card.boundaries:
            r = b.resource
            words = self._claim_words(r.name, r.database, r.route, b.via and b.via.split(".")[-1], b.relays_to)
            if not words:
                continue
            texts = []
            for ref in b.evidence:
                rr, p, _ = self._resolve(ref, repo)
                f = Path(self.s["repos"][rr]["path"]) / p
                texts.append(f.read_text(errors="replace").lower() if f.is_file() else "")
            if not any(w in t for w in words for t in texts):
                out.append(f"{b.direction} {r.kind} {r.name}: no evidence file mentions {sorted(words)[:4]}; check you cited the right file")
        return out

    def submit(self, task_id: str, payload: dict) -> dict:
        issued = self.s["issued"].get(task_id)
        if not issued:
            kind, _, subject = task_id.partition(":")
            done = {"service_card": self.s.get("service_cards", {}), "library_card": self.s.get("library_cards", {}),
                    "placement": {"all": True} if self.s.get("placement") else {}}
            if kind in done and subject in done[kind]:
                issued = {"type": kind, "subject": subject}
                self.s["issued"][task_id] = issued
            else:
                return {"ok": False, "errors": [f"unknown task {task_id}. Submit with the task's `id` field (e.g. "
                                                f"list_units:units). Amend a finished card with service_card:<unit id>, "
                                                f"library_card:<library> or placement:all; otherwise call next_task"]}
        kind, subject = issued["type"], issued["subject"]
        warnings: list[str] = []
        units_repo = lambda sid: next(u["repo"] for u in self.s["units"] if u["id"] == sid)
        try:
            if kind == "list_units":
                ul = UnitList.model_validate(payload)
                errs = [e for u in ul.units for e in self._check_evidence(u.deployables, u.repo)]
                ids = [u.id for u in ul.units]
                errs += [f"duplicate id {i}" for i in set(ids) if ids.count(i) > 1]
                if errs:
                    return {"ok": False, "errors": errs}
                self.s["units"] = [u.model_dump() for u in ul.units]
            elif kind == "library_card":
                card = LibraryCard.model_validate(payload)
                errs = [e for fn in card.functions for e in self._check_evidence(fn.evidence, subject)]
                if errs:
                    return {"ok": False, "errors": errs}
                self.s["library_cards"][subject] = card.model_dump(by_alias=True)
            elif kind == "service_card":
                card = ServiceCard.model_validate(payload)
                errs = self._check_card(card)
                if errs:
                    return {"ok": False, "errors": errs}
                warnings += self._unmentioned(card, units_repo(card.service))
                self.s["service_cards"][subject] = card.model_dump(by_alias=True)
                self.s["questions"] = [q for q in self.s["questions"] if q["about"] != subject or q.get("answer")]
                for q in card.open_questions:
                    self._add_question(q, subject)
            elif kind == "placement":
                pc = PlacementCard.model_validate(payload)
                first = next(iter(self.s["repos"]))
                errs = [e for n in pc.nodes for e in self._check_evidence(n.evidence, first)]
                errs += [e for p in pc.placements for e in self._check_evidence(p.evidence, first)]
                known = {n.id for n in pc.nodes} | set(self.s.get("placement_nodes", {}))
                errs += [f"placement of {p.node}: runs_on {p.runs_on} is not a node you listed" for p in pc.placements if p.runs_on not in known]
                errs += [f"node {n.id}: runs_on {n.runs_on} is not a node you listed" for n in pc.nodes if n.runs_on and n.runs_on not in known]
                if errs:
                    return {"ok": False, "errors": errs}
                self.s["placement"] = pc.model_dump()
                self.s.setdefault("placement_nodes", {}).update({n.id: n.model_dump() for n in pc.nodes})
                for q in pc.open_questions:
                    self._add_question(q, "placement")
            elif kind in ("resolve_gap", "resolve_gaps"):
                batch = {subject: GapResolution.model_validate(payload)} if kind == "resolve_gap" \
                    else GapBatch.model_validate(payload).resolutions
                if kind == "resolve_gaps":
                    known = set(self.gaps())
                    errs = [f"{g}: not an open gap" for g in batch if g not in known]
                    if errs:
                        return {"ok": False, "errors": errs}
                errs = [f"{g}: {e}" for g, res in batch.items() for c in res.cards for e in self._check_card(c)]
                if errs:
                    return {"ok": False, "errors": errs}
                for gid, res in batch.items():
                    for c in res.cards:
                        self.s["service_cards"][c.service] = c.model_dump(by_alias=True)
                        self.s["questions"] = [q for q in self.s["questions"] if q["about"] != c.service or q.get("answer")]
                        for q in c.open_questions:
                            self._add_question(q, c.service)
                        warnings += self._unmentioned(c, units_repo(c.service))
                    if res.question:
                        self._add_question(res.question, gid)
                    self.s["gaps"][gid] = {"resolution": res.resolution, "note": res.note}
        except ValidationError as e:
            return {"ok": False, "errors": [f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()]}
        del self.s["issued"][task_id]
        self.save()
        out = {"ok": True, "next": "call next_task"}
        if warnings:
            out["warnings"] = warnings
        return out

    def active_units(self) -> dict[str, dict]:
        return {u["id"]: u for u in self.s["units"] or [] if u.get("status", "active") != "obsolete"}

    def retire(self, unit_id: str, note: str) -> dict:
        for u in self.s["units"] or []:
            if u["id"] == unit_id:
                u["status"], u["status_note"] = "obsolete", note
                self.save()
                return {"ok": True}
        return {"ok": False, "errors": [f"no unit {unit_id}"]}

    def _check_card(self, card: ServiceCard) -> list[str]:
        units = {u["id"]: u for u in self.s["units"] or []}
        if card.service not in units:
            return [f"service {card.service} is not in the unit list"]
        repo = units[card.service]["repo"]
        return [e for b in card.boundaries for e in self._check_evidence(b.evidence, repo)]

    def _add_question(self, q: str, about: str):
        if any(x["question"].strip().lower() == q.strip().lower() for x in self.s["questions"]):
            return
        nid = max((x["id"] for x in self.s["questions"]), default=0) + 1
        self.s["questions"].append({"id": nid, "about": about, "question": q, "answer": None})

    def answer(self, qid, text: str) -> dict:
        qid = int(str(qid).removeprefix("question:"))
        for q in self.s["questions"]:
            if q["id"] == qid:
                q["answer"] = text
                self.save()
                return {"ok": True}
        return {"ok": False, "errors": [f"no question {qid}"]}

    # ---- link --------------------------------------------------------------------------

    def resource_id(self, res: dict, scope: str | None = None) -> str:
        res = {**res, "name": _mask_ips(res["name"])}
        kind = res["kind"]
        if scope and res["name"].startswith("ipc://"):
            return _slug(f"{kind}-{scope}-{res['name']}")
        if kind in DB_KINDS:
            return _slug(f"{res.get('database') or res['name'].split('.')[0]}-{kind}")
        if kind == "path":
            return _slug("path-" + res["name"].split("{")[0].rstrip("/*"))
        return _slug(f"{kind}-{res['name']}")

    def link(self) -> dict[str, dict]:
        self._routes = None
        units = self.active_units()
        nodes: dict[str, dict] = {}
        for u in units.values():
            card = self.s["service_cards"].get(u["id"], {})
            nodes[u["id"]] = {"id": u["id"], "name": u["name"], "kind": "operation" if u["kind"] == "operation" else "service",
                              "summary": card.get("summary") or u["summary"], "repo": u["repo"],
                              "part_of": u.get("part_of"), "depends_on": [], "flows_to": [], "_evidence": {}}
        for sid, card in self.s["service_cards"].items():
            if sid not in nodes:
                continue
            for b in card["boundaries"]:
                tgts = self._target(b, units, sid)
                for tgt in tgts if isinstance(tgts, list) else [tgts]:
                    if tgt is None or tgt == sid:
                        continue
                    self._add_node(nodes, tgt, b, sid)
                    why = _first_sentence(b["purpose"])
                    d = b["direction"]
                    if b.get("sites"):
                        why = f"{why} (at {', '.join(b['sites'])})"
                    if b["resource"]["kind"] in ("http", "grpc") and _route_of(b["resource"]):
                        why = f"{why} ({_route_of(b['resource'])})"
                    if d in ("write", "delete"):
                        self._edge(nodes[sid], "flows_to", tgt, why, b["evidence"])
                        nodes[tgt].setdefault("_writers", set()).add(sid)
                    if d in ("read", "requires", "call"):
                        self._edge(nodes[sid], "depends_on", tgt, why, b["evidence"])
                        nodes[tgt].setdefault("_readers", set()).add(sid)
        self._collapse_relays(nodes)
        for repo, ds in self.s["deployables"].items():
            for d in ds:
                if d["kind"] != "pipeline_config" or self.s["repos"][repo]["role"] != "subsystem":
                    continue
                pid = "pipeline-" + _slug(d["pipeline"] or d["name"])
                qid = self.resource_id({"kind": "queue", "name": d["deposits_to"]})
                nodes.setdefault(pid, {"id": pid, "name": d["pipeline"] or d["name"], "kind": "operation",
                                       "summary": f"Scheduled pipeline ({d['schedule']}) from {d['file']}",
                                       "repo": repo, "depends_on": [], "flows_to": [], "_evidence": {}})
                nodes.setdefault(qid, {"id": qid, "name": d["deposits_to"], "kind": "queue",
                                       "summary": f"queue {d['deposits_to']}", "depends_on": [], "flows_to": [], "_evidence": {}})
                self._edge(nodes[pid], "flows_to", qid, f"scheduled work ({d['schedule']})", [d["evidence"]])
                nodes[qid].setdefault("_writers", set()).add(pid)
        for pn in (self.s.get("placement_nodes") or {}).values():
            nodes.setdefault(pn["id"], {"id": pn["id"], "name": pn["name"], "kind": pn["kind"], "summary": pn["summary"],
                                        "runs_on": pn.get("runs_on"), "depends_on": [], "flows_to": [],
                                        "_evidence": {"runs_on:" + (pn.get("runs_on") or ""): pn["evidence"]}})
        for p in (self.s.get("placement") or {}).get("placements", []):
            if p["node"] in nodes:
                nodes[p["node"]]["runs_on"] = p["runs_on"]
                nodes[p["node"]]["_evidence"].setdefault("runs_on", []).extend(p["evidence"])
        for nid, n in nodes.items():
            if n["kind"] == "operation" and not n.get("runs_on") and n.get("part_of") in nodes:
                n["runs_on"] = n["part_of"]
        for gid, g in self.s["gaps"].items():
            if g["resolution"] == "manual":
                nid = gid.split(":", 1)[1]
                if nid in nodes:
                    nodes[nid]["_writers"] = nodes[nid].get("_writers", set()) | {"manual"}
                    nodes[nid]["summary"] = f"{nodes[nid]['summary']}; filled manually: {g['note']}"
        for n in nodes.values():
            if n.get("_tables"):
                n["summary"] = f"{n['_dbkind']} database {n['name']}; tables: {', '.join(sorted(n['_tables']))}"
        return self._fold(nodes, self._route_folds())

    @staticmethod
    def _fold(nodes: dict, merges: dict[str, str]) -> dict:
        """Fold each `from` node into `to`: edges, evidence and references move over.
        Chains (a -> b, b -> c) resolve to their end."""
        def end(x, seen=()):
            return end(merges[x], seen + (x,)) if x in merges and merges[x] not in seen + (x,) else x
        merges = {a: end(a) for a in merges}
        for a, b in merges.items():
            if a not in nodes or a == b:
                continue
            if b not in nodes:
                nodes[b] = {**nodes[a], "id": b}
            else:
                for f in ("depends_on", "flows_to"):
                    for e in nodes[a].get(f, []):
                        if not any(x["target"] == e["target"] for x in nodes[b][f]):
                            nodes[b][f].append(e)
                for k, v in nodes[a].get("_evidence", {}).items():
                    nodes[b]["_evidence"].setdefault(k, []).extend(v)
                for k in ("_writers", "_readers"):
                    if nodes[a].get(k):
                        nodes[b][k] = nodes[b].get(k, set()) | nodes[a][k]
            del nodes[a]
        for n in nodes.values():
            for f in ("depends_on", "flows_to"):
                seen, kept = set(), []
                for e in n.get(f, []):
                    e = {**e, "target": merges.get(e["target"], e["target"])}
                    if e["target"] != n["id"] and e["target"] not in seen:
                        seen.add(e["target"])
                        kept.append(e)
                n[f] = kept
            for k in ("runs_on", "part_of"):
                if n.get(k) in merges:
                    n[k] = merges[n[k]]
        return nodes

    def _route_folds(self) -> dict[str, str]:
        """A server is one node: operations that only serve routes of their parent (route groups,
        blueprints, Django apps) fold into it."""
        units = self.active_units()
        out = {}
        for uid, u in units.items():
            card = self.s["service_cards"].get(uid) or {}
            if u["kind"] == "operation" and u.get("part_of") in units and any(
                    b["direction"] == "serve" and b["resource"]["kind"] in ("http", "grpc") for b in card.get("boundaries", [])):
                out[uid] = u["part_of"]
        return out

    def _collapse_relays(self, nodes: dict):
        """Draw writer -> final reader across routers: when a unit forwards queue A to queue B,
        each writer of A flows to each reader of B, labelled with the router."""
        relays = []
        for sid, card in self.s["service_cards"].items():
            for b in card["boundaries"]:
                if b.get("relays_to") and b["resource"]["kind"] == "queue":
                    scope = self._ipc_scope(sid)
                    a = self.resource_id(b["resource"], scope)
                    z = self.resource_id({"kind": "queue", "name": b["relays_to"]}, scope)
                    relays.append((a, z, sid))
        hops = {}
        for a, z, sid in relays:
            hops.setdefault(a, []).append((z, sid))

        def final(q, seen):
            out = []
            for z, sid in hops.get(q, []):
                if z in seen:
                    continue
                readers = [r for r in nodes.get(z, {}).get("_readers", set()) if r != sid]
                out += [(r, sid) for r in readers] + final(z, seen | {z})
            return out

        for a in hops:
            for w in nodes.get(a, {}).get("_writers", set()):
                if w not in nodes or w == "manual":
                    continue
                for r, via in final(a, {a}):
                    if r != w:
                        self._edge(nodes[w], "flows_to", r, f"via {nodes.get(via, {}).get('name', via)}", [])

    def _add_node(self, nodes: dict, tgt: str, b: dict, sid: str):
        res = b["resource"]
        if tgt not in nodes:
            if tgt.startswith("volume-"):
                m = next(m for m in self.storage_for(sid, res["name"]) if self.storage_id(m) == tgt)
                nodes[tgt] = {"id": tgt, "name": m["volume"] or m["export"], "kind": "storage",
                              "summary": f"{m['type'].upper()} export {m['export']}, mounted at {m['target']}" if m["type"] == "nfs"
                              else f"{m['type']} {m['export']} mounted at {m['target']}",
                              "depends_on": [], "flows_to": [], "_evidence": {}}
            else:
                name = (tgt.removeprefix("ext-") if tgt.startswith("ext-")
                        else res.get("database") or res["name"] if res["kind"] in DB_KINDS else res["name"])
                note = (self.s["gaps"].get(f"unresolved-call:{tgt}") or self.s["gaps"].get(f"unresolved-path:{tgt}") or {}).get("note")
                nodes[tgt] = {"id": tgt, "name": name, "kind": EXPLORER_KIND.get(res["kind"], "external"),
                              "summary": note or f"{res['kind']} {res['name']}", "depends_on": [], "flows_to": [], "_evidence": {}}
        if res["kind"] == "queue" and res.get("database"):
            host = _slug(res["database"])
            nodes[tgt]["part_of"] = host if host in nodes or any(u["id"] == host for u in self.s["units"] or []) else "ext-" + host
        if res["kind"] in DB_KINDS:
            nodes[tgt]["_dbkind"] = res["kind"]
            nodes[tgt].setdefault("_tables", set()).add(res["name"].split(".")[-1])

    def _route_index(self) -> list[tuple[list[str], str]]:
        if getattr(self, "_routes", None) is None:
            self._routes = []
            for sid, card in self.s["service_cards"].items():
                for b in card["boundaries"]:
                    if b["direction"] == "serve" and b["resource"]["kind"] in ("http", "grpc"):
                        for one in (_route_of(b["resource"]) or "").split(","):
                            segs = _route_segments(one)
                            if len([x for x in segs if x not in ("{}", "*")]) >= 1:
                                self._routes.append((segs, sid))
        return self._routes

    def _server_for(self, route: str | None, caller: str | None) -> str | None:
        """The unit that serves `route`: its served route is a suffix of the called one (prefixes
        such as /api differ by proxy), with at least two fixed segments in common."""
        called = _route_segments(route)
        if len([x for x in called if x != "{}"]) < 2:
            return None
        best = None
        same = lambda a, b: a == b or "{}" in (a, b)
        units = self.active_units()
        for segs, sid in self._route_index():
            if sid == caller:
                continue
            fixed = [x for x in segs if x not in ("{}", "*")]
            narrow = 0.1 if units.get(sid, {}).get("kind") == "operation" else 0
            if segs and segs[-1] == "*":
                head = segs[:-1]
                generic = len(fixed) == 1 and re.fullmatch(r"v\d+|api", fixed[0])
                for i in range(len(called) - len(head)):
                    if generic and i:
                        break
                    if all(same(called[i + k], head[k]) for k in range(len(head))) and len(fixed) >= 1:
                        score = len(fixed) - 0.5 + narrow
                        if best is None or score > best[0]:
                            best = (score, sid)
            elif len(segs) <= len(called) and all(same(x, y) for x, y in zip(called[-len(segs):], segs)) and len(fixed) >= 2:
                if best is None or len(fixed) + narrow > best[0]:
                    best = (len(fixed) + narrow, sid)
        return best[1] if best else None

    def _mounts_of(self, unit_id: str) -> list[dict]:
        unit = next((u for u in self.s["units"] or [] if u["id"] == unit_id), None)
        if not unit:
            return []
        own = [m for d in self._deployables_of(unit) for m in d.get("mounts") or []]
        parent = next((u for u in self.s["units"] if u["id"] == unit.get("part_of")), None)
        if not own and parent:
            own = [m for d in self._deployables_of(parent) for m in d.get("mounts") or []]
        if not own:
            kids = [u for u in self.s["units"] if u.get("part_of") == unit_id]
            own = [m for k in kids for d in self._deployables_of(k) for m in d.get("mounts") or []]
        defined = {(x["volume"], x["target"]): x for ds in self.s["deployables"].values() for d in ds
                   for x in d.get("mounts") or [] if x["type"] in ("nfs", "bind")}
        return [defined.get((m["volume"], m["target"]), m) if m["type"] == "volume" else m for m in own]

    @staticmethod
    def _seg_match(target: str, pattern: str) -> bool:
        """Whether a mount at `target` backs paths matching `pattern`, segment by segment:
        <x>, {x}, * match any segment, {a,b} matches a or b, ... matches the rest."""
        ts = [x for x in target.split("/") if x]
        ps = [x for x in pattern.split("/") if x]
        if not ps or re.fullmatch(r"<[^>]*>|\{[^}]*\}|\*|\.\.\.", ps[0]):
            return False
        for i, t in enumerate(ts):
            if i >= len(ps):
                return bool(re.fullmatch(r"<[^>]*>|\{[^},]*\}|\*", ps[-1]))
            p = ps[i]
            if p == "..." or p.startswith("...") :
                return True
            if p.startswith("{") and p.endswith("}") and "," in p:
                if t not in p[1:-1].split(","):
                    return False
            elif re.fullmatch(r"<[^>]*>|\{[^},]*\}|\*", p):
                continue
            elif "<" in p or "{" in p or "*" in p:
                rx = re.sub(r"<[^>]*>|\{[^}]*\}|\*", "[^/]+", re.escape(p).replace("\\<", "<").replace("\\>", ">").replace("\\{", "{").replace("\\}", "}").replace("\\*", "*"))
                if not re.fullmatch(rx, t):
                    return False
            elif p != t:
                return False
        return True

    def storage_id(self, m: dict) -> str:
        """volume-<name>, or volume-<name>-<export tail> when one volume name means
        different exports in different stacks (e.g. `raw` at each site)."""
        name = m.get("volume") or m.get("export")
        exports = {x.get("export") for ds in self.s["deployables"].values() for d in ds
                   for x in d.get("mounts") or [] if (x.get("volume") or x.get("export")) == name}
        if len(exports) > 1 and m.get("export"):
            return "volume-" + _slug(name + "-" + "-".join(m["export"].strip("/").split("/")[-3:-1] or [m["export"]]))
        return "volume-" + _slug(name)

    def storage_for(self, unit_id: str, path: str) -> list[dict]:
        """Mounts that back `path` for this unit (every site's, for a site placeholder)."""
        hits = [m for m in self._mounts_of(unit_id)
                if m["type"] in ("nfs", "bind", "host") and self._seg_match(m["target"], path)]
        if not hits:
            return []
        out, seen = [], set()
        for m in hits:
            sid = self.storage_id(m)
            nested = any(o["target"].startswith(m["target"].rstrip("/") + "/") for o in hits)
            if not nested and sid not in seen:
                seen.add(sid)
                out.append(m)
        return out

    def _target(self, b: dict, units: dict, unit_id: str | None = None) -> str | list[str] | None:
        res, d = b["resource"], b["direction"]
        if d == "serve":
            return None
        if res["kind"] == "path" and res["name"].startswith("/run/secrets/"):
            return None
        if res["kind"] == "path" and unit_id:
            st = self.storage_for(unit_id, res["name"])
            if st:
                return [self.storage_id(m) for m in st]
        if res["kind"] in ("http", "grpc"):
            name = re.split(r"[\s/]", res["name"].strip(), maxsplit=1)[0]
            if name in units:
                return name
            server = self._server_for(_route_of(res), unit_id) or self._server_named(name, unit_id, _route_of(res))
            if server:
                return server
            return "ext-" + _slug(name)
        return self.resource_id(res, self._ipc_scope(unit_id))

    def _server_named(self, name: str, caller: str | None, route: str | None = None) -> str | None:
        """The serving unit a called name means: the same id, the id with or without one of
        the site's service prefixes (SHERLOCK_KIT_SERVICE_PREFIXES), or the one
        serving unit whose id starts with the name (`flows` -> `flows-api`)."""
        servers = sorted({sid for _, sid in self._route_index() if sid != caller})
        n = _slug(name)
        cands = [n] + [c for p in _SERVICE_PREFIXES for c in (f"{p}-{n}", n.removeprefix(f"{p}-"))]
        for cand in cands:
            if cand in servers:
                return cand
        starts = [sid for sid in servers if sid.startswith(n + "-")]
        if len(starts) > 1 and route:
            first = (_route_segments(route) or [""])[0]
            starts = [sid for sid in starts if any(segs[:1] == [first] for segs, x in self._route_index() if x == sid)]
            if len(starts) > 1:
                starts = starts[:1] if starts[0].endswith("-api") else starts
        return starts[0] if len(starts) == 1 else None

    def _ipc_scope(self, unit_id: str | None) -> str | None:
        """ipc sockets exist only on one host, so their ids carry the unit's repo."""
        u = self.active_units().get(unit_id) if unit_id else None
        return u["repo"] if u else None

    def _call_search_term(self, nid: str) -> str | None:
        """A route the subsystem calls on this target, the most distinctive thing to search for."""
        for card in self.s["service_cards"].values():
            for b in card["boundaries"]:
                r = b["resource"]
                if r["kind"] in ("http", "grpc") and "ext-" + _slug(re.split(r"[\s/]", r["name"].strip(), maxsplit=1)[0]) == nid:
                    route = r.get("route") or (r["name"].split(" ", 1)[1] if " " in r["name"] else "")
                    common = {"services", "service", "status", "health", "metrics", "events", "query", "version", "containers", "results"}
                    words = [w for w in re.split(r"[/{}]+", route) if len(w) > 6 and not w.startswith("<") and w.lower() not in common]
                    if words:
                        return max(words, key=len)
        return None

    @staticmethod
    def _edge(node: dict, field: str, target: str, why: str, evidence: list[str]):
        key = "why" if field == "depends_on" else "what"
        if not any(e["target"] == target for e in node[field]):
            node[field].append({"target": target, key: why})
        node["_evidence"].setdefault(f"{field}:{target}", []).extend(evidence)

    def gaps(self) -> dict[str, dict]:
        nodes = self.link()
        writers = {k: sorted(v.get("_writers", ())) for k, v in nodes.items() if v.get("_writers")}
        readers = {k: sorted(v.get("_readers", ())) for k, v in nodes.items() if v.get("_readers")}
        out = {}
        for nid, n in nodes.items():
            if nid.startswith("ext-"):
                out[f"unresolved-call:{nid}"] = {"gap": "unresolved_call", "node": nid, "callers": readers.get(nid, []),
                                                 "search": self._call_search_term(nid),
                                                 "question": f"What is '{n['name']}'? A unit of this subsystem under another name, "
                                                             "another subsystem, or an external system? Say what it is in note."}
            elif nid.startswith("path-"):
                out[f"unresolved-path:{nid}"] = {"gap": "unresolved_path", "node": nid, "users": sorted(set(readers.get(nid, []) + writers.get(nid, []))),
                                                 "question": "Which storage backs this path where these units run (an NFS export, local disk, "
                                                             "object store)? Check the deployables' volumes; if the host side is not in "
                                                             "the repos, ask_human."}
            elif n["kind"] in ("database", "queue", "storage") and nid in writers and nid not in readers:
                out[f"no-reader:{nid}"] = {"gap": "no_reader", "node": nid, "writers": writers[nid],
                                           "question": "Who reads what these services write here, or is it a final output?"}
            elif n["kind"] in ("database", "queue", "storage") and nid in readers and nid not in writers:
                out[f"no-writer:{nid}"] = {"gap": "no_writer", "node": nid, "readers": readers[nid],
                                           "search": n["name"] if n["kind"] == "queue" else None,
                                           "question": "Who writes what these services read here, or is it external?"}
        out.update(self._unset_addresses())
        return out

    _SETTINGS_FILE = re.compile(r"(\.(ya?ml|json|toml|ini|cfg|conf|env|service|properties|sh)|/Dockerfile[^/]*|/\.env[^/]*)$")
    _WHERE = {"env": "the environment variable {key}", "config": "the config key {key}", "cli": "the option {key}",
              "unknown": "somewhere the code does not show"}

    def _settings_texts(self, repo: str) -> list[str]:
        """The deploy and config files of a studied repo, to search for settings."""
        cache = self.__dict__.setdefault("_settings_cache", {})
        if repo not in cache:
            root = Path(self.s["repos"][repo]["path"])
            parts = []
            for p in deployables.walk(root) if root.is_dir() else []:
                if self._SETTINGS_FILE.search("/" + p.relative_to(root).as_posix()) and p.stat().st_size < 512_000:
                    try:
                        parts.append(p.read_text())
                    except (UnicodeDecodeError, OSError):
                        pass
            cache[repo] = parts
        return cache[repo]

    def _address_set(self, unit: dict, src: str, key: str) -> bool:
        """Whether anything the study read gives `key` a value for this unit: a deployable's
        environment, a default in the code, or a deploy or config file of a studied repo."""
        if src == "env":
            for d in self._deployables_of(unit):
                env = d.get("environment") or {}
                if key in env and (env[key] is not None or deployables.SECRET_KEY.search(key)):
                    return True
            if any(e["key"] == key and e.get("has_default") for e in self.s["scan"].get(unit["repo"], {}).get("env_reads", [])):
                return True
        segs = [s for s in re.split(r"[.:/]", key) if s] if src == "config" else [key]
        k = re.escape(segs[-1])
        pattern = {"env": rf"(\b{k}\s*[=:]|name:\s*[\"']?{k}\b|\bENV\s+{k}\b)",
                   "config": rf"[\"']?\b{k}[\"']?\s*[=:]",
                   "cli": rf"(?<![\w-]){k}(?![\w-])"}[src]
        repos = [unit["repo"]] + [r for r, v in self.s["repos"].items() if v["role"] == "deploy"]
        if src == "cli" and any(re.search(pattern, json.dumps(d.get("command") or "")) for d in self._deployables_of(unit)):
            return True
        return any(re.search(pattern, text) and all(s in text for s in segs)
                   for r in repos if r in self.s["repos"] for text in self._settings_texts(r))

    def _unset_addresses(self) -> dict[str, dict]:
        """Connections whose target's address comes from a setting nothing the study read sets.
        The agent named the target anyway, perhaps by guessing, so a person says where it is set."""
        units = self.active_units()
        out = {}
        for sid, card in self.s["service_cards"].items():
            unit = units.get(sid)
            if not unit:
                continue
            for b in card["boundaries"]:
                a = b.get("address") or {}
                src, key = a.get("from"), a.get("key")
                if src not in self._WHERE or (src != "unknown" and not key):
                    continue
                if src != "unknown" and self._address_set(unit, src, key):
                    continue
                tgts = self._target(b, units, sid)
                for tgt in [t for t in (tgts if isinstance(tgts, list) else [tgts]) if t and t != sid]:
                    where = self._WHERE[src].format(key=key)
                    out[f"unset-address:{sid}:{tgt}"] = {
                        "gap": "unset_address", "node": tgt, "unit": sid, "address": a, "evidence": b["evidence"],
                        "question": f"{sid} takes the address of {tgt} from {where}, but no deployment or config "
                                    f"file in the study sets it. Where is it set, and does it point at {tgt}?"}
        return out

    # ---- export ------------------------------------------------------------------------

    FRAMEWORK = {"cron": "other", "docker-swarm": "docker-swarm", "docker-compose": "docker-compose",
                 "kubernetes": "kubernetes", "systemd": "systemd", "other": "other"}
    ADDRESS = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|\b(?:tcp|udp|ipc|ws|wss)://\S+|\b[a-z][\w.-]*:\d{2,5}\b|\bports?\s+\d{2,5}"
                         r"|\b(?:tcp|udp)\s*:\s*\d{2,5}\b", re.I)

    def _conform(self, nodes: dict) -> dict:
        """Fit the System Explorer schema: operations named <system>-<name> and run on their
        service, resource nodes cite the code that touches them, and every runnable node has a
        deployment block (framework unknown when nothing says)."""
        rename = {}
        for nid, n in nodes.items():
            if n["kind"] == "operation" and n.get("part_of") not in nodes:
                n["kind"] = "service"
            if n["kind"] == "operation" and n.get("part_of") in nodes:
                parent = n["part_of"]
                short = nid.removeprefix(parent + "-")
                rename[nid] = f"{parent}-{short}"
                n["name"] = short
                n["runs_on"] = parent
        for old, new in rename.items():
            nodes[new] = nodes.pop(old)
            nodes[new]["id"] = new
        for n in nodes.values():
            for f in ("depends_on", "flows_to"):
                for e in n.get(f, []):
                    e["target"] = rename.get(e["target"], e["target"])
            n["_evidence"] = {f"{k.split(':')[0]}:{rename.get(k.split(':', 1)[1], k.split(':', 1)[1])}" if ":" in k else k: v
                              for k, v in n.get("_evidence", {}).items()}
            for k in ("runs_on", "part_of"):
                if n.get(k) in rename:
                    n[k] = rename[n[k]]
        touched: dict[str, list] = {}
        for nid, n in nodes.items():
            for k, refs in n.get("_evidence", {}).items():
                if ":" in k and k.split(":", 1)[0] in ("depends_on", "flows_to"):
                    touched.setdefault(k.split(":", 1)[1], []).extend((n.get("repo"), r) for r in refs)
        cards = self.s["service_cards"]
        for nid, n in nodes.items():
            if n["kind"] in ("database", "queue", "storage", "external") and not any(
                    k for k in n.get("_evidence", {}) if not k.startswith("runs_on")):
                for repo, ref in touched.get(nid, [])[:5]:
                    n["_evidence"].setdefault("touched-by", []).append(ref if "/" in ref and ref.split("/")[0] in self.s["repos"] else f"{repo}/{ref}" if repo else ref)
            if n["kind"] in ("service", "web-app", "database", "queue") and not n.get("deployment"):
                dep = (cards.get(nid) or {}).get("deployment") or {}
                fw = self.FRAMEWORK.get(dep.get("framework"), "unknown")
                n["deployment"] = {"framework": fw, **({"name": dep.get("name") or nid} if fw not in ("unknown", "other") else {})}
        return self._close_hosts(nodes)

    @staticmethod
    def _close_hosts(nodes: dict) -> dict:
        """Every part_of names a node: a queue over a brokerless library has no host, and a host
        nobody studied becomes an external node, citing the code that uses its queues."""
        hosted: dict[str, list[str]] = {}
        for nid, n in nodes.items():
            host = n.get("part_of")
            if host and host not in nodes:
                if host.removeprefix("ext-") in _BROKERLESS:
                    del n["part_of"]
                else:
                    hosted.setdefault(host, []).append(nid)
        for host, members in hosted.items():
            refs = [r for m in members for rs in nodes[m].get("_evidence", {}).values() for r in rs]
            names = ", ".join(nodes[m].get("name") or m for m in members[:3]) + (", …" if len(members) > 3 else "")
            nodes[host] = {"id": host, "name": host.removeprefix("ext-"), "kind": "external",
                           "summary": f"Hosts queues the studied code uses ({names}); not itself studied.",
                           "depends_on": [], "flows_to": [], "_evidence": {"hosts": list(dict.fromkeys(refs))[:5]}}
        return nodes

    REVIEW = "Generated by sherlock-kit; check before merging."
    ADDRESS_ID = re.compile(r"(?:^|-)(?:addr[0-9a-f]{5,}|(?:tcp|udp)-.*-\d{2,5})(?:-|$)")
    FILE_LIKE = re.compile(r"\.(?:ya?ml|json|toml|ini|cfg|conf|pkl|p|npy|npz|pt|txt|csv|html|py|sh|sqlite3?|db)$"
                           r"|^/(?:etc|dev|proc|sys)/|^/var/run/", re.I)
    KEEP_FILE = re.compile(r"\.(?:pem|crt|key)$|/certs?/|^/dev/", re.I)  # a person decides on these
    FILE_SET = re.compile(r"[*{<]|YYYY", re.I)  # a pattern names a set of files: a data area

    def _scrub_text(self, text: str) -> str:
        """Text with network addresses taken out: an aside holding only addresses goes, any
        other address becomes "its configured address"."""
        addr = rf"(?:<address>|{self.ADDRESS.pattern})(?:[-:]\d{{2,5}})*"
        text = re.sub(rf"\s*\((?:\s|,|;|and|or|{addr})*\)", "", text, flags=re.I)
        text = re.sub(addr, "its configured address", text, flags=re.I)
        return re.sub(r"\s{2,}", " ", text).strip()

    def _clean(self, nodes: dict[str, dict]) -> dict[str, dict]:
        """Drop path nodes that are single files or devices (certificates stay), and give ids
        built from an address a plain id from the node's name. self.renamed maps old ids to new."""
        def single_file(name: str) -> bool:
            return bool(self.FILE_LIKE.search(name)) and not self.KEEP_FILE.search(name) and not self.FILE_SET.search(name)
        gone = {nid for nid, n in nodes.items() if nid.startswith(("path-", "volume-")) and single_file(str(n.get("name", "")))}
        self.renamed = {}
        taken = set(nodes) - gone
        for nid in sorted(taken):
            if self.ADDRESS_ID.search(nid):
                base = _slug(self._scrub_text(str(nodes[nid].get("name", ""))).replace("its configured address", "")) or "endpoint"
                new, i = base, 2
                while new in taken or self.ADDRESS_ID.search(new):
                    new, i = f"{base}-{i}", i + 1
                self.renamed[nid] = new
                taken.add(new)
        out = {}
        for nid, n in nodes.items():
            if nid in gone:
                continue
            n = {**n, "id": self.renamed.get(nid, nid)}
            for k in ("runs_on", "part_of"):
                if n.get(k) in gone:
                    n.pop(k)
                elif n.get(k) in self.renamed:
                    n[k] = self.renamed[n[k]]
            for f in ("depends_on", "flows_to"):
                n[f] = [{**e, "target": self.renamed.get(e["target"], e["target"])} for e in n.get(f, []) if e["target"] not in gone]
            out[n["id"]] = n
        return out

    def _scrub(self, obj):
        """Every text in obj without network addresses; links and ids are left alone."""
        if isinstance(obj, str):
            return obj if re.match(r"^https?://", obj) else self._scrub_text(obj)
        if isinstance(obj, list):
            return [self._scrub(x) for x in obj]
        if isinstance(obj, dict):
            return {k: (v if k in ("id", "target", "runs_on", "part_of") else self._scrub(v)) for k, v in obj.items()}
        return obj

    def node_docs(self, cards_url: str = "") -> dict[str, dict]:
        """The nodes as they are written to node files: sources as links, the kit's review note,
        no network addresses. Nodes cite their card at `cards_url` when given."""
        scrub = self._scrub
        out = {}
        for nid, n in self._clean(self._conform(self.link())).items():
            n = {k: v for k, v in n.items() if not k.startswith("_") or k == "_evidence"}
            ev = n.pop("_evidence")
            repo = n.get("repo")
            files: dict[str, set] = {}
            for key, refs in ev.items():
                for ref in refs:
                    r, path, _ = self._resolve(ref, repo or self.s["units"][0]["repo"])
                    files.setdefault(f"{r}/{path}", set()).add(key.split(":")[0])
            n["sources"] = [{"kind": "deploy-file" if _DEPLOY_FILE.search(f) else "code",
                             "ref": f"https://github.com/{self.s['org']}/{f.split('/', 1)[0]}/blob/HEAD/{f.split('/', 1)[1]}",
                             "covers": sorted(c)} for f, c in files.items()]
            card_id = next((c for c in self.s["service_cards"] if nid == c or nid.endswith("-" + c)), None)
            if card_id and cards_url:
                ref = f"{cards_url.rstrip('/')}/systems/cards/services/{card_id}.yaml"
                n["sources"].append({"kind": "kit", "ref": ref, "title": "Kit card", "covers": ["depends_on", "flows_to"]})
            if repo:
                n["repo"] = f"https://github.com/{self.s['org']}/{repo}"
            n = {k: v for k, v in n.items() if v not in (None, [], {})}
            n["review"] = self.REVIEW
            out[nid] = scrub(n)
        return out

    def card_docs(self) -> dict[str, dict]:
        """systems/cards/<services|libraries>/<name>.yaml -> card, no network addresses."""
        return {f"systems/cards/{sub}/{name}.yaml": self._scrub(card)
                for sub, cards in (("services", self.s["service_cards"]), ("libraries", self.s["library_cards"]))
                for name, card in cards.items()}

    def export(self, into: Path, cards_url: str | None = None) -> list[Path]:
        """Node and card files under `into`. Nodes cite their card at `cards_url` (the web address
        of `into`), by default worked out from the GitHub clone `into` is in; with neither, they
        cite only the code, since a source must be a link Sherlock can open."""
        import yaml
        cards_url = (cards_url or _github_folder_url(into) or "").rstrip("/")
        written = []
        docs = {f"systems/nodes/{n['kind']}/{nid}.yaml": n for nid, n in self.node_docs(cards_url).items()}
        for rel, doc in {**docs, **self.card_docs()}.items():
            p = into / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
            written.append(p)
        return written

    def status(self) -> dict:
        s = self.s
        return {"subsystem": s.get("subsystem"), "repos": {r: v["role"] for r, v in s.get("repos", {}).items()},
                "units": len(self.active_units()) if s.get("units") is not None else None,
                "library_cards": f"{len(s.get('library_cards', {}))}/{len(self._library_order()) if s.get('repos') else 0}",
                "service_cards": f"{len(set(s.get('service_cards', {})) & set(self.active_units()))}/{len(self.active_units()) if s.get('units') else 0}",
                "open_gaps": len([g for g in self.gaps() if g not in s.get("gaps", {})]) if s.get("units") else None,
                "questions": [q for q in s.get("questions", []) if not q.get("answer")]}


class Joined(Study):
    """Several studies merged for linking: units, cards, deployables and placement from each,
    so queues, routes, databases and volumes join across subsystems."""

    def __init__(self, workdirs: list[Path], merges: dict[str, str] | None = None, edits: dict | None = None):
        self.workdir = None
        self.path = None
        self.merges = merges or {}
        self.edits = edits or {}
        merged = {"org": None, "subsystem": "joined", "repos": {}, "deployables": {}, "units": [], "library_cards": {},
                  "service_cards": {}, "gaps": {}, "questions": [], "placement": {"nodes": [], "placements": []},
                  "placement_nodes": {}, "modules": {}, "scan": {}, "studies": []}
        owner: dict[str, str] = {}
        for wd in workdirs:
            s = Study(Path(wd)).s
            merged["org"] = merged["org"] or s["org"]
            merged["studies"].append({"workdir": str(wd), "subsystem": s["subsystem"]})
            for r, v in s["repos"].items():
                if r not in merged["repos"] or v["role"] == "subsystem":
                    merged["repos"][r] = v
            for r, ds in s.get("deployables", {}).items():
                merged["deployables"].setdefault(r, ds)
            for u in s.get("units") or []:
                if u["id"] in owner and s["repos"].get(u["repo"], {}).get("role") != "subsystem":
                    continue
                merged["units"] = [x for x in merged["units"] if x["id"] != u["id"]] + [u]
                owner[u["id"]] = s["subsystem"]
                if u["id"] in s.get("service_cards", {}):
                    merged["service_cards"][u["id"]] = s["service_cards"][u["id"]]
            merged["library_cards"].update(s.get("library_cards", {}))
            merged["gaps"].update(s.get("gaps", {}))
            merged["placement_nodes"].update(s.get("placement_nodes", {}))
            for p in (s.get("placement") or {}).get("placements", []):
                merged["placement"]["placements"].append(p)
            merged["modules"].update(s.get("modules", {}))
        self.s = merged

    def save(self):
        pass

    def link(self) -> dict[str, dict]:
        """Linked nodes, with the user's merges applied: each `from` node folds into `to`."""
        nodes = self._fold(super().link(), self.merges)
        return self._apply_edits(nodes, self.edits) if self.edits else nodes

    @staticmethod
    def _apply_edits(nodes: dict, edits: dict) -> dict:
        """Operator review applied to the joined graph: drop, add, rename and annotate.
        Fails loudly on ids that do not exist, so a stale edit is noticed."""
        def need(nid):
            if nid not in nodes:
                raise KeyError(f"edit names unknown node {nid!r}")
            return nodes[nid]
        key = lambda f: "why" if f == "depends_on" else "what"
        for r in edits.get("rename", []):
            n = need(r["id"])
            new = r.get("to", r["id"])
            n.update({k: r[k] for k in ("name", "kind", "summary", "runs_on", "part_of") if k in r}, id=new)
            if new != r["id"]:
                nodes[new] = nodes.pop(r["id"])
                for m in nodes.values():
                    for f in ("depends_on", "flows_to"):
                        for e in m.get(f, []):
                            if e["target"] == r["id"]:
                                e["target"] = new
                    for k in ("runs_on", "part_of"):
                        if m.get(k) == r["id"]:
                            m[k] = new
        for d in edits.get("drop_node", []):
            need(d["id"])
            del nodes[d["id"]]
            for m in nodes.values():
                for f in ("depends_on", "flows_to"):
                    m[f] = [e for e in m.get(f, []) if e["target"] != d["id"]]
        for d in edits.get("drop_edge", []):
            n = need(d["from"])
            before = len(n.get(d["field"], []))
            n[d["field"]] = [e for e in n.get(d["field"], []) if e["target"] != d["to"]]
            if len(n[d["field"]]) == before:
                raise KeyError(f"no edge {d['from']} {d['field']} {d['to']}")
        for a in edits.get("add_edge", []):
            n = need(a["from"])
            need(a["to"])
            n.setdefault(a["field"], [])
            if not any(e["target"] == a["to"] for e in n[a["field"]]):
                n[a["field"]].append({"target": a["to"], key(a["field"]): a["why"]})
            n["_evidence"].setdefault(f"{a['field']}:{a['to']}", []).extend(a.get("evidence", []))
        for a in edits.get("note_edge", []):
            n = need(a["from"])
            e = next((e for e in n.get(a["field"], []) if e["target"] == a["to"]), None)
            if e is None:
                raise KeyError(f"no edge {a['from']} {a['field']} {a['to']}")
            e[key(a["field"])] = f"{e[key(a['field'])]} ({a['note']})"
        for a in edits.get("note_node", []):
            n = need(a["id"])
            n["summary"] = f"{n.get('summary') or ''} {a['note']}".strip()
        return nodes

    def overlaps(self, limit: int = 60) -> list[dict]:
        """Pairs of nodes that may be one thing under two names, for the user to confirm:
        similar names, or the same queue port on two host spellings. Siblings that differ in
        one word each (deleter-north, deleter-south) are left out."""
        from sherlock_kit.graph import common_words, tokens
        nodes = self.link()
        units = self.active_units()
        kinds = {"database", "queue", "storage", "external", "service", "operation"}
        cand = [n for n in nodes.values() if n["kind"] in kinds]
        common = common_words(nodes.values())
        tok = {n["id"]: {t for t in tokens(n, common=common) if len(t) > 1} - {"ext", "queue", "volume", "path", "object", "store", "other", "tcp", "ipc"}
               for n in cand}
        df: dict[str, int] = {}
        for ts in tok.values():
            for t in ts:
                df[t] = df.get(t, 0) + 1
        rare = lambda ts: {t for t in ts if df[t] <= 3}
        port = lambda n: re.match(r"queue-tcp-(.+)-(\d+)$", n["id"])
        out = []
        for i, a in enumerate(cand):
            for b in cand[i + 1:]:
                if a["id"] in units and b["id"] in units:
                    continue
                why = None
                pa, pb = port(a), port(b)
                if pa and pb:
                    if pa.group(2) == pb.group(2) and pa.group(1) != pb.group(1):
                        why = f"same port {pa.group(2)} on two host spellings"
                elif "queue" in (a["kind"], b["kind"]) and not ({a["kind"], b["kind"]} <= {"queue", "external"}):
                    continue
                elif a["id"].startswith("queue-") and b["id"].startswith("queue-"):
                    continue
                elif a["id"].startswith("path-") and b["id"].startswith("path-") and (a["id"].startswith(b["id"]) or b["id"].startswith(a["id"])):
                    continue
                else:
                    ta, tb = tok[a["id"]], tok[b["id"]]
                    shared = rare(ta & tb)
                    sibling = len(ta - tb) == 1 and len(tb - ta) == 1 and a["kind"] == b["kind"]
                    compatible = a["kind"] == b["kind"] or "external" in (a["kind"], b["kind"])
                    if shared and not sibling and compatible and len(ta & tb) / len(ta | tb) >= 0.34:
                        why = f"similar names ({', '.join(sorted(ta & tb))})"
                if why:
                    out.append({"a": a["id"], "b": b["id"], "kinds": [a["kind"], b["kind"]],
                                "summaries": [_mask_ips(a.get("summary", ""))[:160], _mask_ips(b.get("summary", ""))[:160]],
                                "why": why, "question": f"Are {a['id']} and {b['id']} the same thing?"})
        out.sort(key=lambda o: (not o["why"].startswith("same port"), o["a"]))
        return out[:limit]
