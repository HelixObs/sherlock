"""Stage 0: sort an org's repos into service, library, deploy, docs or dormant, from the
GitHub API alone (no clones, no LLM)."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

DORMANT_AFTER = timedelta(days=730)

_DEPLOY = re.compile(r"(^|/)(docker-)?compose[^/]*\.ya?ml$|(^|/)(k8s|kubernetes|helm|charts|stacks|ansible|playbooks)/|\.service$|(^|/)Chart\.yaml$|(^|/)roles/[^/]+/tasks/|(^|/)[^/]*playbook[^/]*\.ya?ml$|(^|/)inventor(y|ies)/|(^|/)ansible\.cfg$")
_DOCKERFILE = re.compile(r"(^|/)Dockerfile[^/]*$")
_PY_MANIFEST = re.compile(r"^(?!.*(?:^|/)(?:tests?|docs?|examples?)/)(?:[^/]+/){0,2}(pyproject\.toml|setup\.py|setup\.cfg|requirements[^/]*\.txt)$")
_CODE = re.compile(r"\.(py|pyx|c|cc|cpp|cxx|h|hpp|go|js|ts|rs|java)$")
_GIT_DEP = re.compile(r"github\.com[/:]([\w.-]+)/([\w.-]+?)(?:\.git)?(?:[@#/\s\"']|$)", re.I)
_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _gh(path: str, raw: bool = False) -> str | None:
    cmd = ["gh", "api", path]
    if raw:
        cmd += ["-H", "Accept: application/vnd.github.raw"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip().lower())


def list_repos(org: str) -> list[dict]:
    out = subprocess.run(
        ["gh", "api", "--paginate", f"orgs/{org}/repos?per_page=100&type=all",
         "--jq", ".[] | {name, archived, fork, pushed_at, language, default_branch, size, description}"],
        capture_output=True, text=True, check=True,
    ).stdout
    return [json.loads(l) for l in out.splitlines() if l.strip()]


def _deps_from(path: str, text: str) -> tuple[str | None, set[str], set[str]]:
    """(package name, dependency names, github org/repo refs) from one manifest."""
    name, deps = None, set()
    refs = {f"{o}/{r}".lower() for o, r in _GIT_DEP.findall(text)}
    if path == "pyproject.toml":
        try:
            t = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return None, deps, refs
        proj, poetry = t.get("project", {}), t.get("tool", {}).get("poetry", {})
        name = proj.get("name") or poetry.get("name")
        for d in proj.get("dependencies", []) + sum(proj.get("optional-dependencies", {}).values(), []):
            if m := _REQ_NAME.match(d):
                deps.add(norm(m.group(1)))
        for section in [poetry.get("dependencies", {})] + [g.get("dependencies", {}) for g in poetry.get("group", {}).values()]:
            deps |= {norm(k) for k in section if k.lower() != "python"}
    elif path == "setup.py":
        if m := re.search(r"name\s*=\s*['\"]([^'\"]+)", text):
            name = m.group(1)
        if m := re.search(r"install_requires\s*=\s*\[(.*?)\]", text, re.S):
            for d in re.findall(r"['\"]([^'\"]+)['\"]", m.group(1)):
                if mm := _REQ_NAME.match(d):
                    deps.add(norm(mm.group(1)))
    elif path == "setup.cfg":
        if m := re.search(r"^name\s*=\s*(\S+)", text, re.M):
            name = m.group(1)
        if m := re.search(r"install_requires\s*=\s*\n((?:[ \t]+.*\n?)+)", text):
            for d in m.group(1).splitlines():
                if mm := _REQ_NAME.match(d):
                    deps.add(norm(mm.group(1)))
    else:
        for line in text.splitlines():
            line = line.split("#")[0].strip()
            if line and not line.startswith("-") and (m := _REQ_NAME.match(line)):
                deps.add(norm(m.group(1)))
    return (norm(name) if name else None), deps, refs


def inspect(org: str, repo: dict) -> dict:
    tree = _gh(f"repos/{org}/{repo['name']}/git/trees/{repo['default_branch']}?recursive=1")
    files = [t["path"] for t in json.loads(tree).get("tree", []) if t["type"] == "blob"] if tree else []
    info = {
        "dockerfiles": [f for f in files if _DOCKERFILE.search(f)],
        "deploy_files": [f for f in files if _DEPLOY.search(f)],
        "workflows": [f for f in files if f.startswith(".github/workflows/")],
        "code_files": sum(1 for f in files if _CODE.search(f)),
        "doc_files": sum(1 for f in files if f.endswith((".md", ".rst"))),
        "cmake": any(f.endswith("CMakeLists.txt") for f in files),
        "package": None, "deps": [], "repo_refs": [],
    }
    deps, refs = set(), set()
    for f in [f for f in files if _PY_MANIFEST.match(f)]:
        text = _gh(f"repos/{org}/{repo['name']}/contents/{f}", raw=True)
        if text:
            name, d, r = _deps_from(f.rsplit("/", 1)[-1], text)
            info["package"] = info["package"] or name
            deps |= d
            refs |= r
    info["deps"], info["repo_refs"] = sorted(deps), sorted(refs)
    return info


def classify(repo: dict, info: dict, now: datetime) -> str:
    pushed = datetime.fromisoformat(repo["pushed_at"].replace("Z", "+00:00"))
    if repo["archived"]:
        return "archived"
    if now - pushed > DORMANT_AFTER:
        return "dormant"
    if any(f.endswith("ansible.cfg") for f in info["deploy_files"]) or (info["deploy_files"] and info["code_files"] < 5):
        return "deploy"
    if info["dockerfiles"] and info["code_files"]:
        return "service"
    if info["package"] or info["cmake"]:
        return "library"
    if info["code_files"]:
        return "code"
    return "docs"


def triage(org: str, workers: int = 8) -> dict:
    repos = [r for r in list_repos(org) if not r["fork"]]
    with ThreadPoolExecutor(workers) as ex:
        infos = list(ex.map(lambda r: inspect(org, r) if not r["archived"] else {}, repos))
    now = datetime.now(timezone.utc)
    by_package = {i["package"]: r["name"] for r, i in zip(repos, infos) if i and i.get("package")}
    by_repo = {f"{org}/{r['name']}".lower(): r["name"] for r in repos}
    out = []
    for r, i in zip(repos, infos):
        if not i:
            out.append({"name": r["name"], "class": "archived", "pushed_at": r["pushed_at"]})
            continue
        internal = {by_package[d] for d in i["deps"] if d in by_package and by_package[d] != r["name"]}
        internal |= {by_repo[x] for x in i["repo_refs"] if x in by_repo and by_repo[x] != r["name"]}
        out.append({
            "name": r["name"], "class": classify(r, i, now), "pushed_at": r["pushed_at"],
            "language": r["language"], "description": r["description"],
            "package": i["package"], "uses": sorted(internal),
            "dockerfiles": i["dockerfiles"], "deploy_files": i["deploy_files"][:50],
            "code_files": i["code_files"], "cmake": i["cmake"],
        })
    live = {x["name"] for x in out if x["class"] in ("service", "deploy", "library", "code")}
    used_by: dict[str, list[str]] = {}
    for x in out:
        if x["name"] in live:
            for u in x.get("uses", []):
                used_by.setdefault(u, []).append(x["name"])
    for x in out:
        x["used_by"] = sorted(used_by.get(x["name"], []))
        if x["class"] == "dormant" and x["used_by"]:
            x["class"] = "library"
    return {"org": org, "generated": now.isoformat(timespec="seconds"), "repos": out}


def summary(t: dict) -> str:
    repos = t["repos"]
    counts: dict[str, int] = {}
    for r in repos:
        counts[r["class"]] = counts.get(r["class"], 0) + 1
    order = ["service", "library", "deploy", "code", "docs", "dormant", "archived"]
    lines = [f"{t['org']}: {len(repos)} repos — " + ", ".join(f"{counts[c]} {c}" for c in order if c in counts)]
    top = sorted((r for r in repos if r.get("used_by")), key=lambda r: -len(r["used_by"]))[:12]
    if top:
        lines.append("in-house libraries used by the most live repos:")
        lines += [f"  {r['name']:<28} {len(r['used_by']):>3}  ({', '.join(r['used_by'][:6])}{'…' if len(r['used_by']) > 6 else ''})" for r in top]
    return "\n".join(lines)
