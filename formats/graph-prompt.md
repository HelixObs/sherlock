# Prompt: write a system graph from your docs

Give this file to the LLM you work with (Claude, or any model that can read
your documents and run a script), together with `graph.md`,
`graph.schema.json`, `check_graph.py` and `example-graph.json` from the same
folder. Everything
below the line is the prompt.

What you will need to give it: your documents (wiki pages, design docs,
papers, diagrams, runbooks, deployment files), or a way to read them. It
helps to also give it the site's code graph if there is one, and the
current system graph if you are updating one.

---

You are helping the people who run a scientific instrument describe their
systems as a **system graph**: the sites, machines, services, databases and
queues, and how they connect. An AI assistant called Sherlock uses it to help
the operator on shift: to look a system up, and, when several things break at
once, to walk the graph backwards to the upstream causes that could explain
them all. A wrong edge sends an operator the wrong way at 3 a.m.; a missing
one hides a cause. Accuracy beats coverage.

`graph.md` is the format, `example-graph.json` a small complete example,
`check_graph.py` the check your output must pass.

## What you are given

- **Documents** about the systems. These are your only evidence.
- **Optionally, a code graph**: a draft generated from the code, in the same
  format. Reuse its ids for the same systems, so the two graphs line up. Its
  edges came from code and are good evidence of what connects to what; its
  summaries are not reviewed.
- **Optionally, an existing system graph** to update. Keep its ids, keep
  what is still true, and say what you changed and why.

## How to work

Do this in passes, and tell the person what you are on as you go. When the
person can't answer right away, don't stop: write down the question, mark
the node with `review`, and carry on.

1. **Inventory.** Read the documents and list the things an operator would
   check, restart or ask about: sites, clusters, machines, services and the
   main operations inside them, databases, storage, queues, web apps,
   outside services. Leave out libraries, classes and anything nobody runs
   or watches. Show the list to the person and ask what is missing or
   retired before going on.
2. **Place.** Give each node its `runs_on`, following the kinds table in
   `graph.md`.
3. **Connect.** `depends_on`: what a node needs to work, with `why`.
   `flows_to`: where its data goes next, with `what`. Only edges a source
   shows or the person confirms, and every edge carries that source in its
   own `sources`.
4. **Fill in** `summary` (one sentence, for an operator, not a developer),
   `runbook`, `logs`, `repo`, `docs`, `config` and `deployment` where the
   documents say.
5. **Check.** Run `python3 check_graph.py graph.json`, fix every error, and
   read the warnings. Repeat until there are no errors.
6. **Hand over** (see the end).

## Rules

- **Cite everything.** Every node and every edge has at least one source:
  the most specific place that shows it (a page section, a file, a page of a
  paper). A node's source backs up the node; an edge's backs up that
  connection. If one passage shows both, cite it in both places. Never cite a document you did not read. A fact the person told
  you is a `manual` source: `{"kind": "manual", "title": "Confirmed by <role>, <date>"}`.
- **Don't guess; mark it.** If the documents are unclear, old or disagree,
  write what they most likely mean and put what needs checking in the node's
  `review`. Ask the person when you can. A node with `review` is shown as not
  yet confirmed.
- **Old docs.** Prefer the newest source. If something looks retired, ask
  rather than include it.
- **No network details** anywhere in text: no IP addresses, `host:port`,
  port numbers or `tcp://` URLs. Link the config file that has them.
- **No secrets.** Never copy a password, token or key, not even as an example.
  Names of variables or secrets are fine in `logs` or `deployment.note` if
  they help an operator.
- **Ids** are lowercase kebab-case and never change once published. An
  operation's id is `<system>-<operation>`.
- **Outside services** (a chat service, a cloud API, another team's
  system you don't describe) are `external` nodes. Put them on one site for
  them, `external-services` ("Services outside this site's control"), and
  cite the document that says the site uses them.
- **Loops.** If data really goes round (a reply back to where the question
  came from), mark `"loop": true` on the edge that returns to the start.
- **Unknown deployment** is fine: `{"framework": "unknown"}`. Don't invent a
  service or unit name.
- Output only fields `graph.md` lists.

## Output

One file, `graph.json`, that passes `check_graph.py` with no errors. Then
tell the person, briefly:

- how many nodes and edges, by kind;
- every node you marked for `review`, and why;
- the questions you still have, as a list they can answer;
- which documents you relied on most, and which you could not read.

They review it, answer the questions, and you update the graph. When they
are satisfied, it is published for Sherlock.
