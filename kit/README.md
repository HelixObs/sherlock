# sherlock-kit

Studies an instrument's repositories into a reviewed system graph: which services run, what
they read and write, how data flows between them. The kit drives the study and decides the
next task; your own local agent (Claude Code, Antigravity, Cursor, …) does the reading.

```bash
pipx install sherlock-kit             # or: pip install -e .

sherlock-kit triage example-org          # sort the org's repos; GitHub API only, no LLM
sherlock-kit init --org example-org --subsystem archive --repos archiver,archive-api --into ../team-graph
sherlock-kit next                         # the next task, as JSON, for your agent
sherlock-kit submit <task_id> result.json
sherlock-kit export                       # nodes and cards in the System Explorer format
sherlock-kit join --into joined --merges merges.yaml --edits edits.yaml <study> <study> ...
sherlock-kit review next --graph joined --key <hand-built graph> --repo archiver
sherlock-kit review decide <item> accept|reject|fix|unsure --note "..." --by operator
```

Study repo by repo, then `join` links them: HTTP calls by served route and service name,
queues by name, databases by name, NFS by export. `review` walks the joined graph one edge (or
group of edges) at a time. Whoever reviews checks each edge against the code and asks the
operator only what the code cannot show: whether something is live, what an external is, and
how to model it. `merges.yaml` and `edits.yaml` hold the answers and are applied on every join.
`score` against a hand-built graph still exists, but a hand-built graph is rarely complete
enough to score against.

## Into a team's graph repo

Run the kit from the root of a repo made from the team-graph template, and export into it:

```bash
sherlock-kit init --org example-org --subsystem archive --repos archiver,archive-api --deploy-repos ansible --into .
sherlock-kit next / submit / answer ...    # the study, as above
sherlock-kit export --into .               # merges into systems/nodes/, prints a report
```

A folder with `graph.config.json` is a team repo, and export merges into it instead of
overwriting it:

- New nodes are written with the kit's `review` note. A node that still has that note is the
  kit's: a rerun may rewrite or delete it. Once a person removes or replaces the note, the node is
  theirs: the kit only adds edges and empty fields (`runs_on`, `part_of`, `repo`, `deployment`),
  and says what it added in a `review` note.
- Nodes the site graph already has (from `.cache/site-graph.json`) are not copied.
- `sherlock-kit.yaml` at the repo's root keeps what the team decided, so a rerun follows it:
  `same` (the kit's id -> the team's or site's id), `different` (pairs that are not the same),
  `drop_node` and `drop_edge` (`{node, field, target}`), and `no_link` (`{node, field}`) for a
  runbook or restart link someone looked for when none of the candidates fit.
- The report lists what changed; `suggest_same`, kit nodes that may be one the team or site
  already has; and `suggest_links`, candidate `runbook` and `deployment.start` links for nodes
  without them, from the site's knowledge base (`--kb`, or `kb_repo` in `graph.config.json`,
  downloaded with `gh`), the node's README and the deploy repos' playbooks. A page or section
  is offered only when its title or heading names the system.
- With `runbook_base` in `graph.config.json` (a GitHub folder with one subfolder per
  operation), each runnable node gets the runbook folder named after it, listed under
  `runbooks_from_base`, and runbooks there are never offered for another node.

The template's `teach-sherlock` skill runs all of this with the team.

## Plugging into an agent

- **Claude Code:** `claude mcp add sherlock-kit -- sherlock-kit --workdir <study folder> mcp`
- **Antigravity, Cursor, Codex, Gemini CLI:** an `mcpServers` entry running the same command.
- **Skill:** copy `sherlock_kit/skill/SKILL.md` into the agent's skills folder.

## Settings

- `SHERLOCK_KIT_WORKDIR`: the study folder, when `--workdir` is not given.
- `SHERLOCK_KIT_SERVICE_PREFIXES`: comma-separated prefixes your services are deployed under but
  called without (`<prefix>-results` called as `results`), or the other way round.

## How it works

1. **Triage** (no LLM): every repo classed as service, library, deploy, docs or dormant, and
   which in-house libraries the most live repos use.
2. **Scan** (no LLM): deployables (compose, Dockerfiles, k8s, systemd, console scripts) and
   candidate boundary sites in Python (`ast`, with import tracking).
3. **Tasks** for the agent: group deployables into units, describe each in-house library's
   effects once, fill in a card per unit, close the gaps linking reveals.
4. **Link and export**: resources become nodes, edges carry evidence, output is the System
   Explorer's `systems/nodes/<kind>/<id>.yaml` plus `systems/cards/`.

Every claim cites `path#L<line>`; `submit` rejects evidence that does not exist. When the code
takes a target's address from an environment variable, config key or option that no deploy or
config file in the study sets (and the code gives no default), the kit asks where it is set
rather than trusting the agent's reading. Secret values
are never recorded. Design: https://claude.ai/artifact/BYZrzU8Wv665G29QBSBehY
