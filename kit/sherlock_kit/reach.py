"""Which files a service's entry point can reach through its imports, so a service card is
studied over its own code and not the whole repo."""

from __future__ import annotations

import ast
import json
import warnings
import re
from pathlib import Path

from sherlock_kit.deployables import SKIP_DIRS, TEST_DIRS, python_modules


def _parse(src: str) -> ast.Module:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(src)


def module_index(root: Path) -> dict[str, Path]:
    """dotted module name -> file, for every module under the repo's top-level packages."""
    idx = {}
    for name, pkg in python_modules(root).items():
        for f in pkg.rglob("*.py"):
            rel = f.relative_to(pkg).with_suffix("").parts
            parts = [name, *rel] if rel[-1] != "__init__" else [name, *rel[:-1]]
            idx[".".join(parts)] = f
    in_pkg = {f for f in idx.values()}
    for f in [*root.rglob("*.py"), *_shebang_scripts(root)]:
        rel = f.relative_to(root)
        if f in in_pkg or set(rel.parts) & (SKIP_DIRS | TEST_DIRS) or (f.parent / "__init__.py").exists():
            continue
        key = f.stem if len(rel.parts) == 1 and f.suffix == ".py" else str(rel.with_suffix("") if f.suffix == ".py" else rel)
        idx.setdefault(key, f)
    for f in root.rglob("*.py"):
        rel = f.relative_to(root).with_suffix("").parts
        if set(rel) & (SKIP_DIRS | TEST_DIRS) or not all(x.isidentifier() for x in rel) or len(rel) < 2:
            continue
        parts = rel[:-1] if rel[-1] == "__init__" else rel
        idx.setdefault(".".join(parts), f)
    return idx


def _shebang_scripts(root: Path) -> list[Path]:
    """Extensionless Python scripts (#!/usr/bin/env python) outside skipped folders."""
    out = []
    for f in root.rglob("*"):
        if f.suffix or not f.is_file() or set(f.relative_to(root).parts) & (SKIP_DIRS | TEST_DIRS):
            continue
        try:
            with f.open("rb") as fh:
                head = fh.readline(80)
        except OSError:
            continue
        if head.startswith(b"#!") and b"python" in head:
            out.append(f)
    return out


def _imports(path: Path, module: str, idx: dict[str, Path]) -> set[str]:
    try:
        tree = _parse(path.read_text(errors="replace"))
    except (SyntaxError, ValueError):
        return set()
    pkg = module if path.name == "__init__.py" else module.rpartition(".")[0]
    out = set()
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = pkg.split(".")[: len(pkg.split(".")) - node.level + 1]
                base = ".".join(parent + ([base] if base else []))
            names = [base] + [f"{base}.{a.name}" for a in node.names]
        for n in names:
            while n:
                if n in idx:
                    out.add(n)
                    break
                n = n.rpartition(".")[0]
    return out


def reachable(root: Path, entry_modules: list[str]) -> set[str]:
    idx = module_index(root)
    seen, todo = set(), [m for m in entry_modules if m in idx]
    while todo:
        m = todo.pop()
        if m in seen:
            continue
        seen.add(m)
        parts = m.split(".")
        for i in range(1, len(parts)):
            parent = ".".join(parts[:i])
            if parent in idx and parent not in seen:
                todo.append(parent)
        todo += [x for x in _imports(idx[m], m, idx) if x not in seen]
    return {str(idx[m].relative_to(root)) for m in seen}


def _plain_command(command) -> str:
    """A command as one shell-like string; Dockerfile exec form (CMD ["python", "-m", "x"]) unwrapped."""
    if isinstance(command, list):
        return " ".join(map(str, command))
    command = re.sub(r"^\s*(CMD|ENTRYPOINT|RUN)\s+", "", command or "")
    if command.startswith("["):
        try:
            return " ".join(map(str, json.loads(command)))
        except ValueError:
            pass
    return command


def entry_modules(root: Path, command, scripts: dict[str, str]) -> list[str]:
    """Best-effort entry modules from a deployable's command line."""
    command = _plain_command(command)
    if not command:
        return []
    idx = module_index(root)
    out = []
    for m in re.findall(r"-m\s+([\w.]+)", command):
        out.append(m)
    scripts_by_rel = {str(f.relative_to(root)): m for m, f in idx.items() if not f.suffix}
    for w in re.split(r"[\s;&|'\"]+", command):
        out += [m for rel, m in scripts_by_rel.items() if w.lstrip("./").endswith(rel)]
    for p in re.findall(r"([\w./-]+\.py)\b", command):
        suffix = p.lstrip("./")
        for mod, f in idx.items():
            if str(f).endswith(suffix) or suffix.endswith(str(f.relative_to(root))):
                out.append(mod)
    first = re.sub(r"^(bash|sh)\s+-c\s+[\"']?", "", command.strip())
    first = re.sub(r"^.*&&\s*", "", first).split()
    if first and first[0] in scripts:
        out.append(scripts[first[0]].split(":")[0])
    if ":" in command and re.fullmatch(r"[\w.]+:[\w.]+", command.strip()):
        out.append(command.split(":")[0])
    files = {}
    for m in dict.fromkeys(out):
        if m in idx:
            files.setdefault(idx[m], m)
    return list(files.values())


def command_hints(root: Path, commands) -> list[dict]:
    """For commands whose entry is not code in this repo (e.g. `scheduler run ... <name>`):
    files that mention the command's distinctive words, as a starting point."""
    idx = module_index(root)
    by_file = {str(f.relative_to(root)): m for m, f in idx.items()}
    words = set()
    for c in commands:
        if isinstance(c, list):
            c = " ".join(map(str, c))
        for w in re.findall(r"[A-Za-z][\w-]{5,}", c or ""):
            if "-" in w or "_" in w or re.search(r"[a-z][A-Z]", w):
                words.add(w)
    out = []
    for f, m in by_file.items():
        text = (root / f).read_text(errors="replace")
        hit = sorted(w for w in words if w in text or w.replace("-", "_") in text)
        if hit:
            out.append({"file": f, "module": m, "mentions": hit})
    return sorted(out, key=lambda h: -len(h["mentions"]))[:8]


def _command_names(fn: ast.FunctionDef) -> set[str]:
    names = set()
    for d in fn.decorator_list:
        call = d if isinstance(d, ast.Call) else None
        f = call.func if call else d
        if isinstance(f, ast.Attribute) and f.attr in ("command", "group"):
            names.add(fn.name.replace("_", "-"))
            for k in call.keywords if call else []:
                if k.arg == "name" and isinstance(k.value, ast.Constant):
                    names.add(str(k.value.value))
            if call and call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
                names.add(call.args[0].value)
    return names


def _imported_names(tree: ast.Module, module: str, path: Path, idx: dict[str, Path]) -> dict[str, str]:
    """local name -> module in this repo, for the module's imports."""
    pkg = module if path.name == "__init__.py" else module.rpartition(".")[0]
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = pkg.split(".")[: len(pkg.split(".")) - node.level + 1]
                base = ".".join(parent + ([base] if base else []))
            for a in node.names:
                full = f"{base}.{a.name}"
                out[a.asname or a.name] = full if full in idx else base
        elif isinstance(node, ast.Import):
            for a in node.names:
                out[(a.asname or a.name).split(".")[0]] = a.name
    return {k: v for k, v in out.items() if any(v == m or v.startswith(m + ".") or m.startswith(v + ".") for m in idx)}


def subcommand_entry(root: Path, cli_modules: list[str], command) -> list[str] | None:
    """Modules a CLI subcommand's function uses, e.g. `archiver replication-stager site-a` ->
    the modules `start_replication_stager` refers to. None when no subcommand matches."""
    if isinstance(command, list):
        command = " ".join(map(str, command))
    words = re.findall(r"[\w][\w-]*", command or "")
    idx = module_index(root)
    pkgs = {m.split(".")[0] for m in cli_modules}
    best = None
    for mod, path in idx.items():
        if mod.split(".")[0] not in pkgs:
            continue
        try:
            tree = _parse(path.read_text(errors="replace"))
        except (SyntaxError, ValueError):
            continue
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            names = _command_names(fn)
            hits = [i for i, w in enumerate(words) if w in names]
            if not hits:
                continue
            pos = max(hits)
            prev = words[pos - 1] if pos else ""
            score = (pos, prev.replace("-", "_") in mod)
            if best is None or score > best[0]:
                best = (score, mod, path, tree, fn)
    if best is None:
        return None
    _, mod, path, tree, fn = best
    imported = _imported_names(tree, mod, path, idx)
    used = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} | \
           {a.value.id for a in ast.walk(fn) if isinstance(a, ast.Attribute) and isinstance(a.value, ast.Name)}
    out = []
    for name in used & set(imported):
        target = imported[name]
        cand = target if target in idx else next((m for m in idx if m.startswith(target + ".") or target.startswith(m)), None)
        if cand:
            out.append(cand)
    return sorted(set(out)) or [mod]


SHELL_LIMIT = 3


def shell_commands(root: Path, scripts: set[str]) -> list[str]:
    """Command lines inside the repo's shell scripts (comments dropped), followed into the
    scripts they call, so `x.service -> run.sh -> python app.py` reaches app.py."""
    out, seen, todo = [], set(), [(s, 0) for s in scripts if s.endswith((".sh", ".bash"))]
    by_name = {}
    for f in root.rglob("*"):
        if f.suffix in (".sh", ".bash") and f.is_file() and not set(f.relative_to(root).parts) & SKIP_DIRS:
            by_name.setdefault(f.name, str(f.relative_to(root)))
    while todo:
        rel, depth = todo.pop()
        if rel in seen or depth > SHELL_LIMIT:
            continue
        seen.add(rel)
        try:
            lines = (root / rel).read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.split(" #", 1)[0].strip()
            if not line or line.startswith("#"):
                continue
            out.append(line)
            for w in re.findall(r"[\w./-]+\.(?:sh|bash)\b", line):
                if (n := w.rsplit("/", 1)[-1]) in by_name:
                    todo.append((by_name[n], depth + 1))
    return out


def class_module(root: Path, names: list[str]) -> list[str]:
    """Modules defining a class with one of these names (config-wired actors like
    `BeamBuffer`), so an actor is studied over its own class and not the launcher."""
    wanted = {n for n in names if n}
    if not wanted:
        return []
    out = []
    for mod, f in module_index(root).items():
        try:
            text = f.read_text(errors="replace")
        except OSError:
            continue
        if not any(f"class {n}" in text for n in wanted):
            continue
        try:
            tree = _parse(text)
        except (SyntaxError, ValueError):
            continue
        if any(isinstance(n, ast.ClassDef) and n.name in wanted for n in tree.body):
            out.append(mod)
    return out
