# sherlock

Sherlock is an AI troubleshooting assistant for the operators on shift. It
answers questions in Slack (and over a small HTTP API) from the
operations knowledge base, the System Explorer graphs and source code on
GitHub, using the Claude API.

Sherlock has no access to logs, metrics, traces or any live system. When a
question needs live state, it says so and walks the operator through
checking it themselves.

## Package layout

```
sherlock/
  api/            The process: HTTP API, and starts the Slack listener
    app.py          FastAPI app — /chat, /chat/{session_id}/reply, /health
    models.py       Request shapes
  slack/          Slack listener (runs inside the API process)
    bot.py          Socket Mode; hands each thread to agent.conversation in-process
  agent/          How an answer is produced
    conversation.py One turn: session, per-thread lock, history, run, errors — shared by HTTP and Slack
    loop.py         Turn loop: Claude call → tools → repeat; prompt caching, cost, Chunk
    prompt.py       Site-neutral system prompt, plus the optional site notes
    prefetch.py     Looks up KB pages and graph nodes named in a question before the first call
    guardrail.py    Rewrites commands in the final answer to use placeholders
  sources/        Reading the site's knowledge (nothing here knows about Claude)
    kb.py           Downloads and searches kb.sqlite3 from the KB repo's releases
    graphs.py       Fetches the system graphs, merges team graphs in, and queries them
    github_tokens.py Which GitHub token goes with a URL: one per owner, from a folder
    check_graph.py  Copy of formats/check_graph.py (a test keeps them identical)
  tools/          What Claude can call: schema + handler, each a thin wrapper over sources/
    kb.py           search_kb, read_doc (credentials redacted on the way out)
    graphs.py       explore_systems, find_shared_causes
    github.py       fetch_github_file
    ask_operator.py ask_operator — pauses for an operator answer (no handler)
  storage/        What Sherlock keeps
    db.py           SQLite file, connections, migrations
    sessions.py     Conversation store: in-memory hot cache, written through to SQLite
    audit.py        Write-only audit log of every exchange
    migrations/     Schema, applied in filename order at startup
  metrics.py      Prometheus metrics on :9102
formats/          What a site must publish for Sherlock to read: kb.md (kb.sqlite3),
                  graph.md (system graphs, with a schema, checker and authoring prompt)
dev/chat.html     Local chat page for poking at /chat
deploy/           Kubernetes (base + per-site overlay), Docker Compose, systemd
kit/              sherlock-kit, a separate package: studies repos into a system graph (see kit/README.md)
```

`kit/` has its own `pyproject.toml` and tests and is not in the image (the
Dockerfile copies only `sherlock/`). Run its tests from its own folder.

Sherlock is one process. With `SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN` set,
it also connects to Slack at startup, in the background, so a Slack
problem never blocks or takes down the API; `/health` reports the Slack
state (`off`, `connecting`, `connected` or `failed: …`).

Dependencies only point down: `api` uses `slack`, `agent` and `storage`;
`slack` uses `agent`; `agent` uses `tools`, `sources` and `storage`;
`tools` uses `sources`; `sources` and `storage` depend on nothing else in
the package.

## Streaming protocol

`/chat` and `/chat/{session_id}/reply` return `application/x-ndjson`, one
JSON `Chunk` per line:

| `type` | Meaning |
|---|---|
| `step` | Narration or a tool call announcement; the last `step` is the answer |
| `evidence` | A tool's raw result |
| `question` | Sherlock is asking the operator something (`ask_operator`) |
| `error` | Unrecoverable error |
| `done` | Finished — includes `input_tokens`, `output_tokens`, `cost_usd`, `model` |

The first `step` chunk from `/chat` carries `data.session_id`.

## Storage

One SQLite file at `$SHERLOCK_DATA_DIR/sherlock.db`, written only by the API
process. With `SHERLOCK_DATA_DIR` unset nothing is persisted.

| Table | Contents |
|---|---|
| `sessions` | Full conversation history per session id (`slack:{channel}:{thread_ts}` or a UUID). Kept indefinitely. Read back to resume a conversation. |
| `audit` | One row per exchange: operator, channel, question, answer, tools used, KB version, cost, latency, whether the guardrail changed anything. **Never read by Sherlock.** Operators paste raw material into conversations, so nothing here may flow back into an answer without review. |
| `schema_migrations` | Migrations applied |

Reading the audit log:

```bash
kubectl -n NAMESPACE exec deploy/sherlock -- \
  sqlite3 /data/sherlock.db "SELECT ts, operator_name, channel, question FROM audit ORDER BY ts DESC LIMIT 20"
```

## Prometheus metrics

| Metric | Labels | Description |
|---|---|---|
| `sherlock_queries_total` | `query_type`, `status` | Questions by type (`chat`, `reply`) and outcome |
| `sherlock_query_duration_seconds` | `query_type` | End-to-end answer latency |
| `sherlock_inflight_requests` | `query_type` | Questions being answered right now |
| `sherlock_tokens_input_total` | `model` | Input tokens |
| `sherlock_tokens_output_total` | `model` | Output tokens |
| `sherlock_tokens_total` | `model` | Input + output tokens |
| `sherlock_cost_usd_total` | `model` | Cumulative cost |
| `sherlock_cost_per_query_usd` | `model` | Cost per question |
| `sherlock_ttfb_seconds` | `model` | Time to first token per model call |
| `sherlock_team_graph_current` | `team` | 1 if the team's latest graph is merged, 0 if its last good copy is used or it is left out |
| `sherlock_github_token_works` | `token` | 1 if GitHub last accepted the token, 0 if it refused it |
| `sherlock_github_token_expiry_timestamp_seconds` | `token` | When the token expires, if GitHub said |
| `sherlock_tool_calls_total` | `tool_name`, `status` | Tool call outcomes |
| `sherlock_tool_call_duration_seconds` | `tool_name` | Tool call latency |

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `ANTHROPIC_API_KEY` | — | Required |
| `SHERLOCK_MODEL` | `claude-sonnet-5-5` | Claude model ID |
| `SHERLOCK_EFFORT` | `medium` | Effort level (`low`–`max`) |
| `SHERLOCK_GUARDRAIL_MODEL` | `claude-haiku-4-5-20251001` | Model that rewrites commands in answers |
| `SHERLOCK_DATA_DIR` | unset | Directory for `sherlock.db`; unset = nothing persisted |
| `GITHUB_TOKEN` | — | GitHub API (KB download, private repos), for any owner without its own token |
| `GITHUB_TOKENS_DIR` | unset | Folder with one file per GitHub owner, named after it and holding its token (`OWNER__REPO` for one repo). Read on every request, so a token added there is used without a restart. Set by all three deployments |
| `KB_REPO` | unset | `owner/repo` whose latest GitHub release holds `kb.sqlite3` ([format](formats/kb.md)); unset = no knowledge base |
| `EXPLORER_GRAPH_URL` | unset | Reviewed system graph ([format](formats/graph.md)), re-checked hourly; unset = no System Explorer |
| `TEAM_GRAPHS_FILE` | unset | Team graphs to merge into the Explorer graph, one per line: a name, then the graph's URL ([Team graphs](formats/graph.md#team-graphs)). All three deployments point it at the site's `team-graphs.txt`; no file = no team graphs |
| `EXPLORER_PAGE_URL` | unset | Base for explorer links (`?node=ID` is appended) |
| `EXPLORER_PAGE_GRAPH_URL` | unset | The graph the Explorer page shows, when it holds fewer nodes than `EXPLORER_GRAPH_URL`: only nodes in it get an explorer link. Unset = every node does |
| `EXPLORER_GRAPH_SOURCE_URL` | unset | Base for links to the Explorer graph's node files (each node's `path` is appended), e.g. `https://github.com/OWNER/REPO/blob/main` |
| `CODE_GRAPH_URL` | unset | Optional graph generated from the code, same format. Either URL may be a GitHub release asset (`https://github.com/OWNER/REPO/releases/download/TAG/FILE`), fetched with the owner's token, so it can live in a private repo |
| `CODE_GRAPH_SOURCE_URL` | unset | Base for links to code-graph node files |
| `SHERLOCK_SITE_NOTES` | unset | Path to a plain-text file appended to the prompt as "About this site": what operators are called, pipeline stages, where runbooks live, who owns what |
| `SHERLOCK_NAME_PREFIXES` | unset | Comma-separated prefixes on graph node ids, so `scheduler` matches `acme-scheduler` |
| `SHERLOCK_METRICS_PORT` | `9102` | Prometheus metrics port |
| `SHERLOCK_METRICS_ADDR` | `0.0.0.0` | Metrics bind address; the compose and systemd setups use localhost |
| `KB_CACHE_PATH` | `/tmp/kb.sqlite3` | Where the downloaded KB is kept; on the data volume it survives restarts |
| `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` | unset | Both set = connect to Slack (Socket Mode); unset = HTTP only |
| `SHERLOCK_DEV_CORS` | unset | Wide-open CORS for `dev/chat.html`. Local machines only |

## Site configuration

The code and prompt know nothing about any particular site. Everything
site-specific comes from configuration: the KB repo, the graph URLs, and
the site notes file, which a deployment typically mounts from a ConfigMap.

## Deploying

```
deploy/
  sites/example/        a site to copy: site.env (settings) + site.md (notes) +
                        team-graphs.txt (optional), shared by all three below;
                        plus k8s-only bits (storage class, ServiceMonitor, image tag).
                        Real sites live in deploy/sites/<site>/ (git-ignored) or in a
                        private repo whose overlay uses this repo's base at a pinned ref
  base/                 Kubernetes, site-neutral: Deployment, Service, data PVC
  compose/              Docker Compose on one machine
  systemd/              native Python install as a systemd service (README.md inside)
  secret.example.yaml   how to create sherlock-secrets on Kubernetes (never applied)
```

| | Kubernetes | Docker Compose | systemd (native) |
|---|---|---|---|
| Start or update | `kubectl apply -k deploy/sites/<site>` | `docker compose up -d` in `deploy/compose` | `sudo deploy/systemd/install.sh <site>` |
| Version | `newTag` (commit SHA) in the overlay | `SHERLOCK_TAG` in `.env` | the checked-out commit |
| Secrets | `sherlock-secrets`, created by hand | `secrets.env` | `/etc/sherlock/secrets.env` |
| GitHub tokens per owner | `sherlock-github-tokens` (optional), live | `github-tokens/`, live | `/etc/sherlock/github-tokens/`, read at start |
| Data | PVC → `/data` | volume → `/data` | `/var/lib/sherlock` |

Releasing: CI pushes `ghcr.io/helixobs/sherlock:<full commit sha>` on every
merge to `main`. Point the deployment at that SHA (or check out that commit
for systemd) and apply; rolling back is the same with the previous SHA.
Changing `site.env`, `site.md` or `team-graphs.txt` and re-applying restarts Sherlock with the
new values on all three.

`GET /health` returns `{"status": "ok", "slack": "connected"}`, plus
`github_tokens` (whether each token last worked and when it expires; never
the token) and `team_graphs` (for each team graph: `current`, `last good
copy` or `left out`, and why) and `team_graphs_file` (lines of
`team-graphs.txt` it had to skip) once they apply.

## Running locally

```bash
pip install -e ".[dev]"
SHERLOCK_DATA_DIR=./data uvicorn sherlock.api.app:app --reload --port 8082
```

Run with `SHERLOCK_DEV_CORS=1` and open [`dev/chat.html`](dev/chat.html)
straight from disk for a chat page that streams through the real agent loop.

## Adding a tool

1. Put any fetching or parsing in `sources/`, then the async handler in a `tools/*.py` module.
2. Add its schema to that module's `DEFINITIONS` and the handler to `HANDLERS`.
3. Add the module to `tools/__init__.py`.
4. Tool calls are timed, counted and run concurrently in `agent/loop.py` automatically.

## Adding a migration

Add `sherlock/storage/migrations/00N_description.sql`. It runs once at the next
startup, recorded in `schema_migrations`.
