"""Stage 1: what runs. Candidate services from Dockerfiles, compose files, k8s manifests,
systemd units and Python console scripts in a checkout."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".tox"}
TEST_DIRS = {"tests", "test", "docs", "examples", "testing"}
SECRET_KEY = re.compile(r"PASS|SECRET|TOKEN|KEY|CREDENTIAL|AUTH", re.I)


def python_modules(root: Path) -> dict[str, Path]:
    """Top-level importable packages in a checkout (flat, src/ and one-level-nested layouts)."""
    out = {}
    for init in root.glob("**/__init__.py"):
        rel = init.relative_to(root).parts
        if set(rel) & (SKIP_DIRS | TEST_DIRS) or len(rel) > 4:
            continue
        pkg = init.parent
        if not (pkg.parent / "__init__.py").exists():
            out.setdefault(pkg.name, pkg)
    return out


def walk(root: Path):
    for p in root.rglob("*"):
        if p.is_file() and not (set(p.relative_to(root).parts) & SKIP_DIRS):
            yield p


def _env_items(env) -> dict[str, str | None]:
    if isinstance(env, dict):
        items = env.items()
    elif isinstance(env, list):
        items = [(e.split("=", 1) + [None])[:2] for e in env if isinstance(e, str)]
    else:
        return {}
    return {str(k): (None if SECRET_KEY.search(str(k)) or v is None else str(v)) for k, v in items}


def _named_volumes(doc: dict) -> dict[str, dict]:
    """Top-level compose volumes backed by NFS or a host path. Server addresses are left out."""
    out = {}
    for name, v in (doc.get("volumes") or {}).items():
        opts = (v or {}).get("driver_opts") or {}
        if opts.get("type") == "nfs" and opts.get("device"):
            out[str(name)] = {"type": "nfs", "export": str(opts["device"]).lstrip(":")}
        elif opts.get("o") == "bind" and opts.get("device"):
            out[str(name)] = {"type": "bind", "export": str(opts["device"])}
    return out


def _mounts(vols, named: dict[str, dict]) -> list[dict]:
    out = []
    for v in _volumes(vols):
        src, _, rest = v.partition(":")
        target = rest.split(":")[0]
        if not target:
            continue
        if src in named:
            out.append({"volume": src, "target": target, **named[src]})
        elif src.startswith(("/", ".", "~")):
            out.append({"volume": None, "target": target, "type": "host", "export": src})
        else:
            out.append({"volume": src, "target": target, "type": "volume", "export": None})
    return out


def _volumes(vols) -> list[str]:
    out = []
    for v in vols or []:
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict) and v.get("target"):
            out.append(f"{v.get('source', '')}:{v['target']}")
    return out


def compose_services(root: Path, path: Path) -> list[dict]:
    try:
        doc = yaml.safe_load(path.read_text())
    except (yaml.YAMLError, UnicodeDecodeError):
        return []
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict):
        return []
    text_lines = path.read_text().splitlines()
    rel = str(path.relative_to(root))
    named = _named_volumes(doc)
    out = []
    for name, svc in doc["services"].items():
        if not isinstance(svc, dict):
            continue
        line = next((i + 1 for i, l in enumerate(text_lines) if re.match(rf"^\s+{re.escape(str(name))}:\s*$", l)), 1)
        out.append({
            "kind": "compose", "name": str(name), "file": rel, "evidence": f"{rel}#L{line}",
            "image": svc.get("image"), "build": svc.get("build"),
            "command": svc.get("command"), "entrypoint": svc.get("entrypoint"),
            "environment": _env_items(svc.get("environment")),
            "env_file": svc.get("env_file"), "volumes": _volumes(svc.get("volumes")),
            "mounts": _mounts(svc.get("volumes"), named),
            "deploy_section": "deploy" in svc,
            "network_mode": svc.get("network_mode"),
            "constraints": ((svc.get("deploy") or {}).get("placement") or {}).get("constraints") or [],
            "replicas": (svc.get("deploy") or {}).get("replicas"),
            "global": (svc.get("deploy") or {}).get("mode") == "global",
        })
    return out


def dockerfile(root: Path, path: Path) -> dict:
    rel = str(path.relative_to(root))
    cmd = None
    for i, l in enumerate(path.read_text(errors="replace").splitlines()):
        if re.match(r"^\s*(CMD|ENTRYPOINT)\b", l, re.I):
            cmd = (l.strip(), f"{rel}#L{i + 1}")
    return {"kind": "dockerfile", "name": path.parent.name if path.parent != root else root.name,
            "file": rel, "context": str(path.parent.relative_to(root)) or ".",
            "command": cmd[0] if cmd else None, "evidence": cmd[1] if cmd else f"{rel}#L1"}


def k8s(root: Path, path: Path) -> list[dict]:
    try:
        docs = list(yaml.safe_load_all(path.read_text()))
    except (yaml.YAMLError, UnicodeDecodeError):
        return []
    rel = str(path.relative_to(root))
    out = []
    for d in docs:
        if not isinstance(d, dict) or d.get("kind") not in ("Deployment", "StatefulSet", "DaemonSet", "CronJob", "Job"):
            continue
        spec = d.get("spec", {})
        pod = (spec.get("jobTemplate", {}).get("spec", {}) if d["kind"] == "CronJob" else spec).get("template", {}).get("spec", {})
        for c in pod.get("containers", []):
            out.append({
                "kind": "k8s", "name": d.get("metadata", {}).get("name"), "file": rel, "evidence": f"{rel}#L1",
                "image": c.get("image"), "command": c.get("command") or c.get("args"),
                "environment": {e["name"]: (None if SECRET_KEY.search(e["name"]) else e.get("value")) for e in c.get("env", []) if "name" in e},
                "volumes": [f"{m.get('name')}:{m.get('mountPath')}" for m in c.get("volumeMounts", [])],
                "schedule": spec.get("schedule"),
            })
    return out


def systemd(root: Path, path: Path) -> dict:
    rel = str(path.relative_to(root))
    text = path.read_text(errors="replace").splitlines()
    exec_line = next(((l.split("=", 1)[1].strip(), i + 1) for i, l in enumerate(text) if l.startswith("ExecStart=")), (None, 1))
    return {"kind": "systemd", "name": path.stem, "file": rel, "command": exec_line[0], "evidence": f"{rel}#L{exec_line[1]}"}


def console_scripts(root: Path, path: Path) -> list[dict]:
    rel = str(path.relative_to(root))
    out = []
    if path.name == "pyproject.toml":
        try:
            t = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError:
            return []
        scripts = t.get("project", {}).get("scripts", {}) | t.get("tool", {}).get("poetry", {}).get("scripts", {})
        for name, target in scripts.items():
            out.append({"kind": "console_script", "name": name, "file": rel, "command": str(target), "evidence": f"{rel}#L1"})
    elif path.name == "setup.py":
        text = path.read_text(errors="replace")
        for m in re.finditer(r"['\"]([\w.-]+)\s*=\s*([\w.]+:[\w.]+)['\"]", text):
            line = text[: m.start()].count("\n") + 1
            out.append({"kind": "console_script", "name": m.group(1), "file": rel, "command": m.group(2), "evidence": f"{rel}#L{line}"})
    return out


def pipeline_config(root: Path, path: Path) -> list[dict]:
    """Scheduled pipeline configs (YAML with `pipeline.steps` and a cron `schedule`):
    steps that deposit work into queues."""
    try:
        doc = yaml.safe_load(path.read_text())
    except (yaml.YAMLError, UnicodeDecodeError):
        return []
    if not isinstance(doc, dict) or not isinstance((doc.get("pipeline") or {}).get("steps"), list):
        return []
    rel = str(path.relative_to(root))
    lines = path.read_text().splitlines()
    sched = doc.get("schedule") or {}
    out = []
    for step in doc["pipeline"]["steps"]:
        work = (step or {}).get("work") or {}
        if not work:
            continue
        line = next((i + 1 for i, l in enumerate(lines) if re.search(rf"name:\s*['\"]?{re.escape(str(step.get('name')))}", l)), 1)
        out.append({"kind": "pipeline_config", "name": str(step.get("name") or doc.get("name")), "file": rel,
                    "evidence": f"{rel}#L{line}", "pipeline": doc.get("name"), "schedule": sched.get("cronspec"),
                    "deposits_to": work.get("pipeline") or step.get("name") or doc.get("name"),
                    "command": work.get("function") or work.get("command"),
                    "matrix": sorted((step.get("matrix") or {}).keys())})
    return out


def ci_images(root: Path) -> set[str]:
    """Image names (without tag) a repo's CI pushes: registry/name references in its workflows."""
    out = set()
    wf = root / ".github" / "workflows"
    for f in wf.glob("*.y*ml") if wf.is_dir() else []:
        for line in f.read_text(errors="replace").splitlines():
            if re.match(r"\s*-?\s*uses:", line) or not re.search(r"image|tags?:|repository|docker (build|push|tag)|push:", line, re.I):
                continue
            for m in re.finditer(r"\b([a-z0-9][a-z0-9_.-]*/[a-z0-9][a-z0-9_.-]*)(?::[\w.${}-]+)?", line):
                name = m.group(1)
                if not name.startswith(("linux/", "actions/", "docker/", "github/", "dev/")) and "." not in name.split("/")[0]:
                    out.add(name)
    return out


def image_base(image: str | None) -> str | None:
    if not image or not isinstance(image, str):
        return None
    return image.split("@")[0].rsplit(":", 1)[0] if ":" in image.split("/")[-1] else image.split("@")[0]


_CRON_LINE = re.compile(r"^\s*((?:@\w+)|(?:\S+\s+\S+\s+\S+\s+\S+\s+\S+))\s+(.+)$")


def crontab(root: Path, p: Path) -> list[dict]:
    """One deployable per job in a crontab file. The job's name is the script or program it runs."""
    rel = str(p.relative_to(root))
    out = []
    for i, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#") or re.match(r"\s*[A-Z_]+=", line):
            continue
        m = _CRON_LINE.match(line)
        if not m:
            continue
        sched, cmd = m.group(1), m.group(2)
        if p.parent.name == "cron.d" or p.suffix == ".d":
            cmd = cmd.split(None, 1)[1] if len(cmd.split(None, 1)) > 1 else cmd
        script = next((w.rsplit("/", 1)[-1] for w in re.split(r"[\s;&|>]+", cmd) if re.search(r"\.(sh|bash|py|pl|rb)$", w)), None)
        name = script.rsplit(".", 1)[0] if script else re.split(r"\s+", cmd.strip())[0].rsplit("/", 1)[-1]
        out.append({"kind": "cron", "name": name, "file": rel, "schedule": sched, "command": cmd.strip(),
                    "evidence": f"{rel}#L{i}"})
    return out


def find(root: Path) -> list[dict]:
    out: list[dict] = []
    for p in walk(root):
        if set(p.relative_to(root).parts[:-1]) & TEST_DIRS:
            continue
        n = p.name
        if n.startswith("Dockerfile"):
            out.append(dockerfile(root, p))
        elif n.endswith((".yml", ".yaml")):
            if "compose" in n or "stack" in str(p.relative_to(root)):
                out += compose_services(root, p)
            elif (pc := pipeline_config(root, p)):
                out += pc
            else:
                text = p.read_text(errors="replace")
                if "kind:" in text and ("Deployment" in text or "CronJob" in text or "StatefulSet" in text):
                    out += k8s(root, p)
        elif n.endswith((".service", ".timer")):
            out.append(systemd(root, p))
        elif n == "crontab" or n.endswith((".crontab", ".cron")) or p.parent.name == "cron.d":
            out += crontab(root, p)
        elif n in ("pyproject.toml", "setup.py"):
            out += console_scripts(root, p)
    return out
