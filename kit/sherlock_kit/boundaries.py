"""Stage 3: candidate boundary sites in Python code, found with the ast module.

High recall, no judgement: every call that may cross a service's edge is listed with its
file and line. Deciding what each one does is the agent's job (stage 4)."""

from __future__ import annotations

import ast
import warnings
import re
from pathlib import Path

from sherlock_kit.deployables import python_modules, walk

# qualified-name prefix -> category
VOCAB = {
    "requests.": "http-client", "httpx.": "http-client", "aiohttp.ClientSession": "http-client",
    "urllib.request.urlopen": "http-client", "urllib3.": "http-client",
    "pymongo.MongoClient": "mongo", "motor.motor_asyncio.": "mongo", "mongoengine.connect": "mongo",
    "psycopg2.connect": "postgres", "psycopg.connect": "postgres", "psycopg.AsyncConnection": "postgres",
    "asyncpg.connect": "postgres", "asyncpg.create_pool": "postgres",
    "sqlalchemy.create_engine": "sql", "sqlalchemy.ext.asyncio.create_async_engine": "sql",
    "databases.Database": "sql", "peewee.": "sql", "sqlite3.connect": "sqlite", "pymysql.connect": "mysql",
    "redis.": "redis", "aioredis.": "redis",
    "boto3.client": "s3", "boto3.resource": "s3", "minio.Minio": "s3",
    "pika.": "queue", "kafka.": "queue", "aiokafka.": "queue", "nats.": "queue", "zmq.": "queue",
    "celery.Celery": "queue",
    "open": "file", "io.open": "file", "h5py.File": "file", "numpy.save": "file", "numpy.savez": "file",
    "numpy.load": "file", "numpy.fromfile": "file", "pandas.read_": "file", "json.dump": "file",
    "shutil.": "file", "os.remove": "file-delete", "os.unlink": "file-delete", "os.rename": "file",
    "os.makedirs": "file", "os.mkdir": "file", "os.listdir": "file", "os.scandir": "file",
    "os.walk": "file", "glob.": "file", "watchdog.": "file",
    "subprocess.": "process", "os.system": "process", "os.popen": "process", "paramiko.": "process",
    "asyncio.create_subprocess_exec": "process", "asyncio.create_subprocess_shell": "process",
    "smtplib.": "smtp", "slack_sdk.": "slack", "slack.": "slack",
    "socket.socket": "socket", "grpc.": "grpc",
}
ENV_READS = {"os.getenv", "os.environ.get", "os.environ.setdefault"}
SERVER_CTORS = {"fastapi.FastAPI", "fastapi.APIRouter", "flask.Flask", "flask.Blueprint", "sanic.Sanic", "sanic.Blueprint", "aiohttp.web.Application"}
ROUTE_METHODS = {"get", "post", "put", "patch", "delete", "route", "websocket", "api_route"}
PATH_METHODS = {"write_text", "write_bytes", "read_text", "read_bytes", "mkdir", "unlink", "rmdir", "rename", "touch", "glob", "rglob", "iterdir"}
DB_METHODS = {"insert_one", "insert_many", "find", "find_one", "update_one", "update_many", "replace_one",
              "delete_one", "delete_many", "aggregate", "bulk_write", "find_one_and_update", "count_documents",
              "fetch", "fetchrow", "fetchval", "executemany"}


def _parse(src: str) -> ast.Module:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(src)


def _qual(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _render(v: ast.AST) -> str | None:
    if isinstance(v, ast.Constant) and isinstance(v.value, str):
        return v.value
    if isinstance(v, ast.JoinedStr):
        out = ""
        for part in v.values:
            if isinstance(part, ast.Constant):
                out += str(part.value)
            else:
                inner = part.value if isinstance(part, ast.FormattedValue) else part
                out += "{" + (ast.unparse(inner) if hasattr(ast, "unparse") else "?") + "}"
        return out
    return None


def _queue_name(call: ast.Call) -> str | None:
    """A work queue's name at a call site: pipeline="x" / f"x-{site}", a {"pipeline": ...} dict,
    or the first string argument of a withdraw/deposit-like call."""
    name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
    queueish = re.search(r"work|deposit|withdraw|queue|bucket", name, re.I)
    for k in call.keywords:
        if queueish and k.arg in ("pipeline", "bucket", "queue") and (r := _render(k.value)):
            return r
    for a in call.args:
        if isinstance(a, ast.Dict):
            for key, val in zip(a.keys, a.values):
                if isinstance(key, ast.Constant) and key.value == "pipeline" and (r := _render(val)):
                    return r
    if any(w in name.lower() for w in ("withdraw", "deposit", "queue")) and call.args and (r := _render(call.args[0])):
        if "/" not in r and " " not in r:
            return r
    return None


def _snippet(src_lines: list[str], node: ast.AST, limit: int = 160) -> str:
    line = src_lines[node.lineno - 1].strip() if node.lineno - 1 < len(src_lines) else ""
    return line[:limit]


class _Scan(ast.NodeVisitor):
    def __init__(self, rel: str, lines: list[str], internal: set[str]):
        self.rel, self.lines, self.internal = rel, lines, internal
        self.aliases: dict[str, str] = {}
        self.types: dict[str, str] = {}
        self.servers: set[str] = set()
        self.sites: list[dict] = []
        self.env: list[dict] = []

    def visit_Import(self, node: ast.Import):
        for a in node.names:
            self.aliases[(a.asname or a.name).split(".")[0]] = a.asname and a.name or a.name.split(".")[0]
            self._internal_import(a.name, node)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        if node.module and node.level == 0:
            for a in node.names:
                self.aliases[a.asname or a.name] = f"{node.module}.{a.name}"
            self._internal_import(node.module, node)

    def _internal_import(self, module: str, node: ast.AST):
        top = module.split(".")[0]
        if top in self.internal:
            self.sites.append({"category": "internal-import", "call": module, "evidence": f"{self.rel}#L{node.lineno}", "code": _snippet(self.lines, node)})

    def resolve(self, q: str) -> str:
        parts = q.split(".")
        for i in range(len(parts) - 1, 0, -1):
            obj = ".".join(parts[:i])
            if obj in self.types:
                return ".".join([self.types[obj], *parts[i:]])
        head, _, rest = q.partition(".")
        base = self.aliases.get(head, head)
        return f"{base}.{rest}" if rest else base

    def visit_Assign(self, node: ast.Assign):
        self._bind(node.targets, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign):
        if node.value is not None:
            self._bind([node.target], node.value)
        self.generic_visit(node)

    def visit_With(self, node):
        for item in node.items:
            if item.optional_vars is not None:
                self._bind([item.optional_vars], item.context_expr)
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def _bind(self, targets, value):
        if isinstance(value, ast.Await):
            value = value.value
        if not (isinstance(value, ast.Call) and (q := _qual(value.func))):
            return
        full = self.resolve(q)
        for t in targets:
            name = _qual(t)
            if not name:
                continue
            if full in SERVER_CTORS:
                self.servers.add(name)
            if full.split(".")[0] in self.internal or any(full == p or (p.endswith((".", "_")) and full.startswith(p)) for p in VOCAB):
                self.types[name] = full

    def _decorators(self, node):
        for d in node.decorator_list:
            f = d.func if isinstance(d, ast.Call) else d
            if isinstance(f, ast.Attribute) and f.attr in ROUTE_METHODS and isinstance(f.value, ast.Name) \
                    and (f.value.id in self.servers or f.value.id in ("app", "router", "bp", "blueprint")):
                route = d.args[0].value if isinstance(d, ast.Call) and d.args and isinstance(d.args[0], ast.Constant) else None
                self.sites.append({"category": "http-route", "call": f"{f.value.id}.{f.attr}", "route": route,
                                   "function": node.name, "evidence": f"{self.rel}#L{d.lineno}", "code": _snippet(self.lines, d)})

    def visit_FunctionDef(self, node):
        self._decorators(node)
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Subscript(self, node: ast.Subscript):
        if (q := _qual(node.value)) and self.resolve(q) == "os.environ" and isinstance(node.slice, ast.Constant):
            self.env.append({"key": node.slice.value, "evidence": f"{self.rel}#L{node.lineno}"})
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict):
        for key, val in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and key.value == "pipeline" and (r := _render(val)):
                self.sites.append({"category": "queue-name", "call": "dict", "queue": r,
                                   "evidence": f"{self.rel}#L{node.lineno}", "code": _snippet(self.lines, node)})
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call):
        q = _qual(node.func)
        if q:
            full = self.resolve(q)
            if full in ENV_READS and node.args and isinstance(node.args[0], ast.Constant):
                read = {"key": node.args[0].value, "evidence": f"{self.rel}#L{node.lineno}"}
                default = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "default"), None)
                if isinstance(default, ast.Constant) and isinstance(default.value, str) and default.value:
                    read["has_default"] = True
                self.env.append(read)
            else:
                cat = next((c for p, c in VOCAB.items() if full == p or (p.endswith((".", "_")) and full.startswith(p))), None)
                if cat is None and full.split(".")[0] in self.internal:
                    cat = "internal-call"
                if cat is None and _queue_name(node):
                    cat = "queue-call"
                if cat is None and isinstance(node.func, ast.Attribute):
                    if node.func.attr in DB_METHODS:
                        cat = "db-method"
                    elif node.func.attr in PATH_METHODS:
                        cat = "path-method"
                if cat:
                    site = {"category": cat, "call": full, "evidence": f"{self.rel}#L{node.lineno}", "code": _snippet(self.lines, node)}
                    q = _queue_name(node)
                    if q:
                        site["queue"] = q
                    if cat == "file" and full in ("open", "io.open"):
                        mode = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "mode"), None)
                        site["mode"] = mode.value if isinstance(mode, ast.Constant) else ("r" if mode is None else "?")
                    self.sites.append(site)
        self.generic_visit(node)


def scan_file(root: Path, path: Path, internal: set[str]) -> tuple[list[dict], list[dict]]:
    rel = str(path.relative_to(root))
    try:
        src = path.read_text(errors="replace")
        tree = _parse(src)
    except (SyntaxError, ValueError):
        return [], []
    s = _Scan(rel, src.splitlines(), internal)
    s.visit(tree)
    return s.sites, s.env


def scan(root: Path, internal: set[str] = frozenset(), include_tests: bool = False) -> dict:
    internal = set(internal) - set(python_modules(root))
    sites, env = [], []
    from sherlock_kit.reach import _shebang_scripts
    for p in [*(p for p in walk(root) if p.suffix == ".py"), *_shebang_scripts(root)]:
        parts = p.relative_to(root).parts
        if not include_tests and any(x in ("tests", "test", "docs", "examples") or x.startswith("test_") for x in parts):
            continue
        s, e = scan_file(root, p, internal)
        sites += s
        env += e
    return {"sites": sites, "env_reads": env}
