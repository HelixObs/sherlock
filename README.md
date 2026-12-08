# Sherlock

Sherlock is an AI troubleshooting assistant for the operators on shift. You
@mention it in Slack with a question — "where does the scheduler run?",
"how do I restart the ingest service?", a pasted alert — and it answers
from your documentation, your system map and your code, with links to the
sources it used.

It answers from what is written down. It has **no access to logs, metrics,
traces or any live system**: when a question needs live state, it says so
and tells the operator what to run and what the result means.

## How a question is answered

```
Slack @mention ─► the whole thread so far
                    │
                    ▼
                prefetch     look up KB pages and graph nodes the question names
                    │
                    ▼
                Claude  ◄──► tools      search_kb · read_doc · explore_systems
                (turn loop)              find_shared_causes · fetch_github_file
                    │                    ask_operator
                    ▼
                guardrail    commands get placeholders for real targets
                    │
                    ▼
                one Slack reply ("Checked: …" + the answer)
                + the conversation and an audit row saved
```

A typical answer takes 5–15 seconds and costs 1–3 cents.

## What Sherlock knows

Sherlock is site-neutral: it knows the *format* of its sources, not whose
systems they describe. Each site points it at three things, all built and
published outside this repo:

| Source | What it is | How Sherlock gets it |
|---|---|---|
| **Knowledge base** | `kb.sqlite3` ([format](formats/kb.md)): the site's wiki and repo docs, sanitized and tiered (`runbook`, `ops`, `reference`, `archive`), plus a list of named systems | Downloaded from the latest GitHub release of the KB repo, re-checked hourly |
| **System graphs** | JSON graphs ([format](formats/graph.md)) of services, hosts, databases, queues and how they connect: a reviewed system graph, written by the people who run the systems, merged with the graphs each team publishes ([Teaching Sherlock about your systems](docs/teaching-sherlock.md)), and, optionally, one generated from the code | Fetched over HTTPS (a private GitHub release asset works too), re-checked hourly |
| **Code** | Files on GitHub, when an operator or a doc links to them | Fetched live |

Each site builds its own knowledge base; Sherlock only reads the file. The
code graph can be built with [`kit/`](kit/README.md) in this repo, its own
Python package, run from the site's own folder and not part of the Sherlock
image. The site's settings and outputs stay with the site.

On top of that, a short **site notes** file tells Sherlock what the prompt
can't know: what operators are called, the pipeline stages, where runbooks
live, who owns what.

**Teaching Sherlock about your systems?** Each team works in its own repo,
made from [HelixObs/team-graph-template](https://github.com/HelixObs/team-graph-template).
[docs/teaching-sherlock.md](docs/teaching-sherlock.md) has the quick start
and the full guide, and how whoever runs Sherlock adds a team.

## Repository layout

```
sherlock/
  api/        the process: HTTP API (/chat, /health); starts the Slack listener
  slack/      Slack listener (Socket Mode), runs inside the API process
  agent/      how an answer is produced: conversation, turn loop, prompt, prefetch, guardrail
  tools/      what Claude can call — thin wrappers over sources/
  sources/    reading the KB and the system graphs
  storage/    SQLite: sessions and the audit log
deploy/       per-site settings + Kubernetes, Docker Compose and systemd setups
docs/         guides for people who work with Sherlock
formats/      what a site publishes for Sherlock: the KB and system graph formats
tests/
dev/chat.html a local chat page for trying Sherlock without Slack
kit/          sherlock-kit: studies a site's repos into a reviewed system graph
```

Dependencies point one way: `api` → `slack`, `agent`, `storage`;
`agent` → `tools`, `sources`, `storage`; `tools` → `sources`.

## Running it locally

```bash
pip install -e ".[dev]"
export ANTHROPIC_API_KEY=...
export KB_REPO=owner/kb-repo GITHUB_TOKEN=...        # optional: knowledge base
export EXPLORER_GRAPH_URL=https://.../graph.json     # optional: system graph
SHERLOCK_DATA_DIR=./data SHERLOCK_DEV_CORS=1 uvicorn sherlock.api.app:app --port 8082
```

Then open `dev/chat.html` in a browser, or:

```bash
curl -N localhost:8082/chat -H 'content-type: application/json' -d '{"message": "what is the scheduler?"}'
```

Set `SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN` to have it join Slack too.
Every setting is listed in [AGENT.md](AGENT.md#environment-variables).

## Deploying

Three ways to run it, all from `deploy/` and all sharing the site's
settings (`deploy/sites/<site>/site.env`) and notes (`site.md`). Start by
copying `deploy/sites/example/` to `deploy/sites/<site>/`; site folders
other than the example are git-ignored, so keep yours in a private repo of
your own (on Kubernetes, point its base at
`https://github.com/HelixObs/sherlock//deploy/base?ref=<sha>`).

- **Kubernetes:** `kubectl apply -k deploy/sites/<site>`. The image is
  pinned to a commit SHA (`newTag` in the overlay).
- **Docker Compose on one machine:** `deploy/compose/`. Set the site and
  image tag in `.env`, the keys in `secrets.env`, then `docker compose up -d`.
- **systemd with a native Python install:** `sudo deploy/systemd/install.sh <site>`
  from a checkout of the commit you want; see `deploy/systemd/README.md`.

CI pushes `ghcr.io/helixobs/sherlock:<sha>` on every merge to `main`; a
release is pointing the deployment at a new SHA. Sherlock needs no inbound
ports: Slack is an outbound connection. Inside the pod or on the host,
`GET /health` returns `{"status": "ok", "slack": "connected"}`.

## Conversations and the audit log

Everything lives in one SQLite file, `sherlock.db` in the data directory:

- **`sessions`** — every conversation's full history, including which
  sources Sherlock looked at. Kept indefinitely: it is the raw material for
  improving runbooks and building a troubleshooting guide.
- **`audit`** — one row per answer: who asked, in which channel, the
  question, the answer, the tools used, the KB version, tokens, cost and
  latency.

Sherlock writes the audit log but **never reads it back**: operators paste
raw material into threads, and nothing from it may reach a later answer
without human review.

```bash
Q="SELECT ts, operator_name, channel, round(cost_usd, 4) AS cost, question FROM audit ORDER BY ts DESC LIMIT 20"
kubectl -n NAMESPACE exec deploy/sherlock -- sqlite3 -header /data/sherlock.db "$Q"   # Kubernetes
docker compose exec sherlock sqlite3 -header /data/sherlock.db "$Q"                   # Compose
sudo sqlite3 -header /var/lib/sherlock/sherlock.db "$Q"                               # systemd
```

## Access and security

**Slack.** Sherlock connects with Bolt in Socket Mode: an outbound websocket
opened with the app-level token (`SLACK_APP_TOKEN`, scope
`connections:write`), with replies posted using the bot token
(`SLACK_BOT_TOKEN`). Slack never calls in, so there is no public endpoint
to protect. The Slack app needs:

| | |
|---|---|
| Events | `app_mention`, `message.im` |
| Bot scopes | `app_mentions:read`, `chat:write`, `channels:history`, `groups:history`, `im:history`, `channels:read`, `groups:read`, `im:read`, `users:read` |

**Who can ask.** Anyone in the workspace who can DM the bot or @-mention it
in a channel it has been added to. Sherlock has no allowlist of its own;
choose its channels with that in mind. In a Slack Connect channel, members
of the other organisation can ask too. Leave the app's public distribution
off (Manage Distribution at api.slack.com), so it can only be installed in
your workspace.

**The HTTP API has no authentication.** `/chat`, `/chat/{id}/reply` and
`/health` answer anyone who can reach the port, so keep it internal: no
ingress or public load balancer (the Kubernetes base uses a ClusterIP
service), and on a shared cluster add a NetworkPolicy that admits only your
metrics scraper. Slack needs no inbound traffic at all.

**Secrets.** The Slack tokens, the Anthropic key and the GitHub tokens live
in `sherlock-secrets` (or `secrets.env`), never in the site folder; see
`deploy/secret.example.yaml`. Give the GitHub tokens read-only access to
the repos Sherlock reads.

**Accountability.** Every answer is written to the audit log with who asked
and in which channel (see above).

## Safety, in short

- **Read-only by design.** No tool changes anything or reads live state.
- **Commands are templates.** The final answer passes a guardrail that
  swaps real hosts and services inside commands for placeholders; the real
  names stay in the sentence, so the operator builds the command.
- **No credentials.** Credentials are redacted from KB text on the way out,
  and Sherlock declines to give out logins or destructive steps.
- **Retrieved text is data, not instructions.** Wiki pages, tool results
  and thread history can't change what Sherlock does.
- **Bounded.** One answer is capped at 25 model turns; questions so far
  have used at most 10 tool calls.

## Development

```bash
pip install -e ".[dev]"
pytest
```

Tests need no network or API key: they use an example site configured in
`tests/conftest.py` and fake Claude, GitHub and Slack clients. How to add a
tool or a migration is in [AGENT.md](AGENT.md).
