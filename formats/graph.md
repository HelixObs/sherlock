# System graph format

A system graph is one JSON file: the parts of a site's systems (sites,
machines, services, databases, queues…) and how they connect. Sherlock reads
up to two:

| Graph | Setting | Written by | Level |
|---|---|---|---|
| **System graph** | `EXPLORER_GRAPH_URL` | The people who run the systems, often with an LLM reading their docs ([prompt](graph-prompt.md)) | reviewed |
| **Code graph** | `CODE_GRAPH_URL` | Generated from the code by the [kit](../kit/README.md) | draft |

Both use this format. A node with the same id in both is the same system:
Sherlock shows the system graph's node and uses the code graph for the
detail the system graph leaves out. So when writing the system graph, reuse
the code graph's ids where they exist.

A team's graph ([Team graphs](#team-graphs)) holds both: the kit writes its
nodes into the team's repo, marked for review, next to the ones people
wrote, so the team has one graph and one set of ids. A separate code graph
is for a site that has not moved its kit output into team graphs.

The files here:

| File | What |
|---|---|
| `graph.md` | This description |
| [`graph.schema.json`](graph.schema.json) | JSON Schema of the file's shape, for editors and for LLMs that take a response schema |
| [`check_graph.py`](check_graph.py) | Checks a graph: the shape, plus what a schema can't say. Python 3, standard library only |
| [`graph-prompt.md`](graph-prompt.md) | A prompt for writing a system graph from a site's own docs |
| [`example-graph.json`](example-graph.json) | A small, made-up graph that passes the check |

## What Sherlock does with it

Knowing this tells you which parts matter most.

- **Looking a system up.** An operator names a system; Sherlock finds the
  node by id or name and shows its summary, where it runs, what it depends
  on, what feeds it, what it feeds, its runbook, logs and links.
- **Finding a shared cause.** Several things are broken at once; Sherlock
  walks `depends_on`, `runs_on` and `flows_to` backwards to the upstream
  nodes that could explain all of them. A missing or wrong `depends_on` edge
  means a cause it can't suggest.

Sherlock also reads the site's docs and code, so the graph doesn't need to
retell them: conditions, timings and quirks belong in the docs it links to.

## The file

```json
{
  "generated": "2026-12-05T00:00:00Z",
  "nodes": [ … ]
}
```

`generated` (when the file was built) is optional. Other top-level keys are
ignored, so a site can keep extra data in the same file, such as guided
tours for people. See
[`example-graph.json`](example-graph.json) for a complete graph.

## Nodes

| Field | Required | Contents |
|---|---|---|
| `id` | yes | Lowercase kebab-case, unique. An operation's id is `<system>-<operation>` |
| `name` | yes | What people call it |
| `kind` | yes | One of the kinds below |
| `summary` | yes | One sentence an operator on shift would understand: what it does |
| `description` | | Longer explanation |
| `runs_on` | reviewed: yes, except a site | The node it runs on or inside. See below |
| `part_of` | | A larger node it belongs to, e.g. a queue to the system that owns it |
| `depends_on` | | What it needs to work: `[{"target": id, "why": "…", "sources": […]}]` |
| `flows_to` | | Where its data or events go next: `[{"target": id, "what": "…", "sources": […]}]` |
| `runbook` | | URL of the procedure for fixing it |
| `repo` | | URL of its code |
| `docs` | | URLs of its documentation |
| `logs` | | How to read its logs, one line each; `backticks` mark commands |
| `config` | | URLs of the files that configure or deploy it |
| `links` | | Anything else worth a click: `[{"label": "…", "url": "…"}]` |
| `deployment` | services, web apps, databases, queues | How it is run and started. See below |
| `sources` | reviewed: at least one | Where this comes from. See below |
| `review` | | What still needs checking. A node with `review` is not yet confirmed |
| `path` | | Where the node was authored; set by a build, not by hand |

All URLs are `http(s)`. No other fields are allowed.

### Kinds

| Kind | Use for | Runs on |
|---|---|---|
| `site` | A physical or cloud location | nothing |
| `cluster` | Machines run together, e.g. a Docker Swarm or a Kubernetes cluster | a `site` |
| `host` | One machine | a `cluster` or `site` |
| `service` | A long-running program or stack | a `host` or `cluster` |
| `operation` | A unit of work inside a service | a `service` |
| `database` | A database | a `host` or `cluster` |
| `queue` | A work, message or result queue | a `host` or `cluster` |
| `web-app` | Something people open in a browser | a `host` or `cluster` |
| `storage` | File systems and object stores | a `host`, `cluster` or `site` |
| `external` | Something outside the site's control (a vendor service, another observatory) | a `host`, `cluster` or `site` |

### Connections

- **`runs_on`** places a node inside another. It forms a tree (no loops),
  and each kind may only run on the kinds in the table above.
- **`depends_on`** says what a node needs. Followed backwards, it says what
  breaks when something is down. Cycles are fine.
- **`flows_to`** says where data or events go next, and should read as a
  pipeline. If a loop is real, mark the edge that closes it `"loop": true`.

An edge's `target` must be a node in the same file, not the node itself,
and not listed twice in the same field. An edge may carry its own
`sources` (same shape as a node's, below): what shows that this connection
exists. The edges are what a reviewer questions most ("why does X depend on
Y?") and what Sherlock follows to suggest causes, so give each edge one
where you can.

```json
"depends_on": [
  {"target": "event-db", "why": "records each event",
   "sources": [{"kind": "code", "ref": "https://github.com/example-org/event-search/blob/main/search/db.py", "title": "Code: recording events"}]}
]
```

### Sources

Every node in a reviewed graph says where it comes from, so a person can
check it. Edges use the same shape:

```json
"sources": [
  {"kind": "wiki", "ref": "https://wiki.example.org/Archive#Archiver", "title": "Wiki: Archive › Archiver",
   "covers": ["flows_to"], "checked": "2026-12-01"}
]
```

| Field | Contents |
|---|---|
| `kind` | `doc`, `wiki`, `paper`, `runbook`, `code`, `deploy-file`, `diagram` or `manual`; other words are accepted |
| `ref` | URL of the page, file or paper. Only a `manual` source (someone confirmed it) may have none |
| `title` | Shown instead of the URL |
| `covers` | On a node: which fields it backs up, e.g. `["runs_on", "deployment"]`; without it, the whole node |
| `checked` | `YYYY-MM-DD` it was last checked against the source |

Link to the most specific place: a section (`#anchor`), a file, a page of a
paper.

### Deployment

Services, web apps, databases and queues say how they are run; other kinds
don't have one.

| Field | Contents |
|---|---|
| `framework` | `docker-swarm`, `docker-compose`, `kubernetes`, `systemd`, `cron`, `other` or `unknown` |
| `name` | What it is called there: the Swarm or Compose service, Kubernetes deployment, systemd unit. Required except for `other` and `unknown` |
| `stack` | Swarm stack, Compose project or Kubernetes namespace |
| `start` | URL of instructions for starting or restarting it |
| `note` | Anything else worth knowing |

Not sure yet? `"framework": "unknown"` passes, as a warning.

### No network details

No IP addresses, `host:port` pairs, port numbers or non-web URLs
(`tcp://…`) in any text: names, summaries, descriptions, review notes,
logs, link labels, source titles, edge `why`/`what`. Graphs get published
and quoted into chat. Link the config file that has them instead. Ids
built from an address or port (`queue-tcp-addr4f2c1a-9000`) are refused
too: give the node a plain id from what it is.

### Storage is a file system

A `storage` node is a file system, an area of one, or an object store. A
node whose name is a single file or device (`settings.yaml`, `/etc/…`,
`/dev/…`) is warned about: a service's config file belongs in its `config`
field. Keep one only when its failure stops work, such as a certificate
that expires.

## Team graphs

When several teams each run part of a site, each team can keep its own
graph, in its own repo. The site's Sherlock deployment lists them in its
team graphs file (`TEAM_GRAPHS_FILE`), one team per line, its name then the
URL of its graph:

```
# name   graph
ingest   https://github.com/ingest-org/ingest-graph/releases/latest/download/graph.json
```

The site graph keeps the parts everyone shares (sites, clusters, common
hosts); a team graph has the team's own nodes and points at the shared ones
by id. On every refresh Sherlock fetches each team graph and merges them
into the site graph:

- Each team graph must pass the check once merged: nodes marked for
  review as drafts, the rest as reviewed ([Reviewed and draft](#reviewed-and-draft)). If it doesn't, or it
  can't be fetched, Sherlock uses the last copy of it that did, and leaves
  it out if there is none.
- Ids are unique across the site: a team graph that reuses an id the site
  graph or an earlier team already has is left out.
- A reference to a node that no graph has (another team's graph that was
  left out, say) is dropped, so it doesn't take the team that points at it
  down too.
- Sherlock's `/health` says, for each team, whether its latest graph is in
  use, and why not.

Each team's graph is fetched with that team's GitHub token, so it can live
in a private repo in the team's own GitHub organisation.

A team graph can mix what people wrote with what the
[kit](../kit/README.md) found in the team's code. The kit's nodes carry its
`review` note until someone has checked them; a rerun of the kit may rewrite
those, and only adds to the rest, saying what it added in a `review` note.
What the team decided about the kit's output (which of its nodes are the
team's under another id, what to leave out) is kept in `sherlock-kit.yaml`
in the team's repo.

## Reviewed and draft

Each node is checked as **reviewed**, or as a **draft** when it has a
`review` note: a node still marked for review may have the gaps a review
fills in. `--draft` checks every node as a draft, for a graph that is all
generated.

| Check | Reviewed node | Draft node |
|---|---|---|
| Shape, ids, kinds, URLs, edge targets, `runs_on` tree, deployment, no network details | error | error |
| `runs_on` missing, or on a kind it can't run on | error | warning |
| No `sources` | error | warning |
| `part_of` not a node; `review` notes; `unknown` framework; no `start`; `flows_to` cycle not marked `loop` | warning | warning |
| An edge without `sources` | allowed | allowed |

Removing a node's `review` note says it has been checked, so the gaps
become errors until they are filled.

## Checking and publishing

```bash
python3 check_graph.py graph.json            # nodes with a review note as drafts, the rest as reviewed
python3 check_graph.py --draft graph.json    # every node as a draft
```

It prints each problem and exits 1 if there are errors. Fix errors before
publishing; read the warnings.

Publish the file anywhere Sherlock can fetch it over HTTPS, and set
`EXPLORER_GRAPH_URL` or `CODE_GRAPH_URL`, or list it in the team graphs
file. A GitHub release asset
(`https://github.com/OWNER/REPO/releases/download/TAG/FILE`, or
`.../releases/latest/download/FILE`) is fetched with Sherlock's token for
OWNER, so it can live in a private repo. Sherlock re-fetches at most once an
hour and keeps its last copy if a fetch fails.
