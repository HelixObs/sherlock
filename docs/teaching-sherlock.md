# Teaching Sherlock about your systems

Sherlock answers the operator on shift: where something runs, what it
depends on, how to restart it, and, when several things break at once,
which upstream part could explain them all. For the systems your team runs,
it can only answer as well as your team has described them.

This guide is for the person on a team who does that describing. You don't
write the description by hand: you have a conversation with an AI coding
agent, which reads your docs and code, asks you what they don't say, and
opens a pull request for your team to review. Plan on an hour or two for a
first pass at a handful of systems.

**Every team works from the template repo,
[HelixObs/team-graph-template](https://github.com/HelixObs/team-graph-template).**
It holds the node files, the checker Sherlock runs, a local viewer, the
publish workflow and the skill your AI agent follows. Don't add your nodes
to the site's shared graph, and don't write `graph.json` by hand: Sherlock
only reads team graphs published from a repo made from the template.

## Quick start

1. **Make your repo.** On GitHub, open
   [HelixObs/team-graph-template](https://github.com/HelixObs/team-graph-template),
   click **Use this template**, and create the repo in your team's own
   organization. Private is fine.
2. **Fill in `graph.config.json`**: your team's name (lowercase, with
   dashes) and the URL of your site's graph, which whoever runs Sherlock
   gives you. Name your reviewers in `.github/CODEOWNERS`.
3. **Teach.** Clone the repo, open your AI coding agent in it (Claude Code,
   or another agent that reads `AGENTS.md`), and say:

   > Teach Sherlock about our system.

   Answer its questions. It ends by opening a pull request.
4. **Review and merge.** Your team reviews the pull request like any other.
   Merging publishes your graph.
5. **Connect it to Sherlock, once.** Give whoever runs Sherlock your team's
   name and your graph's URL
   (`https://github.com/<org>/<repo>/releases/download/graph/graph.json`),
   and arrange a read-only token with them (see
   [Giving Sherlock access](#giving-sherlock-access)).

From then on, every merge reaches Sherlock within the hour.

## What Sherlock learns from you

Your repo holds your team's part of the site's **system graph**: one small
YAML file per thing an operator might check, restart or ask about.

| Kind | For example |
|---|---|
| `host`, `cluster`, `site` | Machines and where they are |
| `service`, `operation` | A long-running program, and the main jobs inside it |
| `database`, `storage`, `queue` | Where data is kept or waits |
| `web-app` | Something people open in a browser |
| `external` | A service outside your control that you rely on |

Each node says what it is, in one sentence for an operator; what it runs
on; what it **depends on** (and why); where its data **flows to** (and
what); and, where your documents say, its runbook, logs, repo, docs, config
and how it is deployed. Every node and every connection cites its
**sources**: the doc, file or page that shows it.

The parts every team shares (sites, clusters, common hosts) are in the
site's own graph. Your nodes point at them by id and never copy them.

Sherlock uses your graph to:

- answer "what is X, where does it run, how do I restart it", with links;
- walk upstream from several failing parts to the causes they share;
- point the operator at your runbook and logs, quoting your sources.

Library code, classes, and anything nobody runs or watches stay out.

## Before you start

**An AI coding agent that works in your repo.** It has to read your files,
run the check and open a pull request, so it must run in a terminal or
editor on a clone: Claude Code, or another coding agent that reads
`AGENTS.md` (such as Codex, Cursor, GitHub Copilot's agent or Gemini CLI).
A chat in a web browser can't do this.

**Python 3.9 or newer, with PyYAML** (`pip install pyyaml`), and the GitHub
CLI (`gh`) logged in, so the agent can open the pull request.

**Your sources, collected.** The agent can only describe what it can read.
Gather links to:

- your code repos (deploy files, compose and Kubernetes manifests, systemd
  units and READMEs are the most useful);
- design docs, papers, slides, wiki pages and runbooks.

If a source is in a system your agent can't reach, paste or save the parts
that matter. Sherlock itself must also be able to open what your nodes
link to when it answers, so prefer sources in repos Sherlock has a token for.

**What matters on shift belongs in a repo.** A restart procedure, a known
failure and its fix, or how to read the logs should not live only in a
private document. When the agent finds one there, it offers to draft a
runbook in your code repo, so Sherlock has the words and not only a link.

## The conversation

Open your agent in a clone of your repo and say **"Teach Sherlock about our
system."** The `teach-sherlock` skill in the repo runs the conversation in
five parts. You can stop at any point and pick up later.

1. **What Sherlock knows now.** It checks your existing nodes and the
   site's shared ones, and tells you in plain words what Sherlock would
   answer about your systems today: what's described, what has no source,
   no runbook or no deployment, and what is marked for review. Then it asks
   which systems to cover and which repos and documents to read.
   If your systems live in code, it offers to **study the code with the
   kit** first (see [Studying your code](#studying-your-code)).
2. **What it would describe.** After reading, it lists the machines,
   services, databases, storage and queues it found. **Check this list
   carefully**: say what is missing, what is retired, and what nobody on
   shift would ever ask about. Nothing is written until you agree.
3. **Writing the nodes.** It writes one file per node and connects them.
   It asks you what the documents don't settle. If you don't know, say so:
   it writes the likeliest answer and records the question under `review`,
   so it shows up in the pull request instead of being guessed silently.
   Anything you tell it is cited as "Confirmed by &lt;your role&gt;, &lt;date&gt;".
4. **Checking.** It runs the same checker Sherlock uses until there are no
   errors. Ask it to **open the viewer** (`python3 tools/graph.py view`) to
   see your graph in your browser, with the shared nodes it hangs off and
   every node's details.
5. **The pull request.** It commits on a new branch and opens a pull
   request that lists what was added or changed, every node marked for
   review and why, the questions still open, and the documents it relied
   on.

Good habits:

- Name the systems the way operators do; the agent uses the names you give.
- Correct it early. A wrong edge sends an operator the wrong way; a missing
  one hides a cause. **Accuracy beats coverage**: five right nodes beat
  twenty doubtful ones.
- When documents disagree, say which one is current.

## Studying your code

For systems that live in code, the agent can run
[sherlock-kit](../kit/README.md) over your repos before writing anything by
hand. The kit finds the services, queues, databases and storage, and the
connections between them, from the code and deployment files, and the agent
does the reading. Plan on about an hour a repo. You need access to the
HelixObs GitHub organisation to install it; ask whoever runs Sherlock.

You are the one who knows what the code can't show, so the kit asks you:
what an unknown service is, whether something is still used, where a setting
that holds an address is set. Its nodes go straight into your repo, each
marked for review, and the agent then goes through its report with you:

- **"Is the kit's X your Y?"** The kit names things its own way. Say yes
  and it uses your id from then on; say no and it stops asking.
- **What it added to your nodes.** It never changes what you wrote; it adds
  connections and empty fields, with a note saying what. Keep what's right;
  what's wrong is recorded so it doesn't come back.
- **Runbook and restart links.** For each system without them, it looks in
  the site's wiki, the repo's README and your Ansible playbooks, and asks
  which is right. Point Sherlock at the instructions you already have; don't
  copy them.
- **What to leave out.** The kit finds every queue and path; drop the ones
  no operator needs.

Your answers are kept in `sherlock-kit.yaml`, so when the code changes you
can run the kit again ("study our code again") and it keeps them. Once you
have checked a node the kit wrote, its note comes off and the kit leaves the
node alone.

## Reviewing the pull request

Review it as you would code, with someone who runs the systems:

- **The list of nodes**: is anything missing, retired or not worth an
  operator's time?
- **Edges**: does each `depends_on` really stop working without its target?
  Does each `flows_to` really carry what it says?
- **`review` notes**: answer them in the pull request; ask the agent to
  update the nodes ("update Sherlock on the archiver: the queue was
  retired in March").
- **Sources**: do they point at the specific section, not just a home page?
- **No network details or secrets**: the check rejects IP addresses, ports
  and `host:port` in any text, but read for anything else that shouldn't be
  shared.

CI runs the check on every pull request. A red check means a broken
reference, a missing source, or an address or port in the text; the error
names the file.

## Publishing

Merging to `main` checks the graph again and publishes `graph.json` on the
repo's release tagged `graph`. Your repo's first merge creates that release.

Sherlock fetches every team's graph about once an hour, checks it, and
merges it with the site's shared nodes and the other teams' graphs. If your
latest graph fails Sherlock's check, or a node id clashes with someone
else's, Sherlock keeps using your **last good version** and its `/health`
page says why. Ask whoever runs Sherlock to look if your change doesn't
show up after an hour.

## Giving Sherlock access

Sherlock needs to read your published graph, and the repos and docs your
nodes link to. For a private repo, create a **fine-grained personal access
token** on GitHub (Settings → Developer settings → Fine-grained tokens):

- **Resource owner**: your team's organization.
- **Repository access**: your graph repo, plus the code repos your nodes
  link to.
- **Permissions**: *Contents: read-only*. Nothing else.
- **Expiration**: as long as your organization allows; note the date.

Hand it to whoever runs Sherlock without pasting it into chat or email in
plain text (or add it yourself, if you have access; see below). Sherlock
keeps one token per organization. `/health` shows whether each token works
and when it expires, never the token itself.

If your organization needs an owner to approve fine-grained tokens, ask
for that first.

## Keeping it current

When a system changes, say in your agent: **"update Sherlock on
&lt;system&gt;"**. It rereads the sources that node cites, changes only what
moved, and opens a pull request. Good moments to do it:

| When | What to say |
|---|---|
| A service moves, is added or is retired | "update Sherlock on &lt;system&gt;" |
| A runbook is written or moves | "update Sherlock on &lt;system&gt;: new runbook at &lt;link&gt;" |
| A `review` question gets answered | "update Sherlock: &lt;the answer&gt;" |
| After an incident where Sherlock was wrong or missing something | "Sherlock didn't know that &lt;…&gt;; update it" |

Node ids never change once published: other teams' graphs and Sherlock's
links point at them. If something is renamed, change its `name`, not its
`id`.

## Working without the agent

Everything the agent does, you can do by hand:

```bash
python3 tools/graph.py check   # build graph.json and check it with the site's shared nodes
python3 tools/graph.py view    # the same, then open the viewer
```

A node is one file, `systems/nodes/<kind>/<id>.yaml`; the repo's
`README.md` has an example, and `tools/graph-format.md` lists every field.

## Common check messages

| Message | What to do |
|---|---|
| `… is not a node in this graph or the site graph; fine if another team's graph has it` (warning) | Fine if another team's graph has that node; otherwise a typo, or a node still to write |
| `the site graph already has this id` | Point at the shared node instead of copying it |
| `add at least one entry under sources (where this comes from)` | Cite where it comes from, or `kind: manual` with who confirmed it and when |
| `… contains '…'; leave addresses and ports out …` | Remove the address and link the config file that has it |
| `… must run on a …, but '…' is a …` | Fix `runs_on`: an operation runs on a service, a service on a host or cluster, a host on a cluster or site |
| `could not fetch the site graph` (warning) | You're offline or the URL in `graph.config.json` is wrong; the check uses the last copy it fetched |
| `marked for review: …` (warning) | Expected; answer them in the pull request. A node marked for review may lack `runs_on` or `sources`; once its note is removed, those are errors |

## Questions

**Does the graph have to be private?** No; it's your team's choice. Only
Sherlock needs to read it.

**Who sees our nodes?** Your repo stays as private as you make it.
Sherlock merges the graphs for its own use and nothing publishes them
together, but operators who ask Sherlock about your systems see what it
answers from them, as they would from your docs.

**Can we point at another team's nodes?** Yes, by id. If their graph is
ever left out, Sherlock drops those edges with a note rather than dropping
your graph.

**Can I use a chat in my browser?** No. The agent has to work in a clone
of the repo to read it, run the check and open the pull request.

**The format changed; what do we do?** Copy the new `tools/check_graph.py`
and `tools/graph-format.md` from the template, run the check, and fix what
it reports.

## For whoever runs Sherlock

To add a team, in Sherlock's deployment for the site:

1. Add a line to `deploy/sites/<site>/team-graphs.txt`: the team's name,
   then its graph URL.
2. Add the team's token, one per GitHub organization (named after it), as
   in [`deploy/secret.example.yaml`](../deploy/secret.example.yaml). On
   Kubernetes and Docker Compose it is picked up without a restart.
3. Apply the deployment (one restart), then check `/health`: the team shows
   under `team_graphs` as `current`, and its token under `github_tokens` as
   working.

How Sherlock fetches, checks and merges team graphs is in
[`formats/graph.md`](../formats/graph.md#team-graphs).
