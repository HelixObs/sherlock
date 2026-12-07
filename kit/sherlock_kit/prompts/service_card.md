# Task: what this unit depends on

`context.unit` is one unit that runs. List its dependencies: what it reads, writes, deletes,
calls or serves outside its own process. That is all the card needs. Do not record line
numbers, config provenance, or review notes; people will read the current code when they
troubleshoot.

Start from `context.reachable_files` (the code this unit can run, including scripts its command
names), `context.candidate_sites` (I/O the static scan flagged; some are noise),
`context.library_effects` (what in-house library calls do: use them instead of re-reading the
library, and set `via` to the function), `context.deployables` (environment and volumes) and
`context.env_reads`.

## One boundary per dependency

- `direction`: `read`, `write`, `delete`, `call` (HTTP/gRPC to another service), `serve` (routes
  this unit serves), `requires` (a path or mount that must exist).
- `resource.kind`: `postgres`, `mongo`, `mysql`, `sqlite`, `redis` (`name` is the table or
  collection, `database` the database), `queue` (work or message queues, ZeroMQ and other
  sockets between processes; `name` is the exact queue name or address, `database` the service
  hosting it), `http`/`grpc` (`name` is the target service only, `route` the route), `s3` or
  `object-store` (bucket or namespace), `path` (container path or pattern), `slack`, `smtp`,
  `other`.
- One boundary per distinct resource, not per call. Several tables of one database used the same
  way may share a boundary only if you list one; prefer the main table.
- Serving: one `serve` boundary per route group, with the group's prefix and a wildcard, e.g.
  `/v1/events/*`. Other studies' calls are joined to this unit by route.
- Calls: `route` is the path called (no host, port or method).
- Name each external service the same bare way every time.
- Record queue and socket addresses exactly as the code or config gives them, IPs included
  (the kit hashes and redacts them). Do not invent host names.
- A router or forwarder lists both ends; on the read end set `relays_to` to the queue it
  forwards to. The kit then draws the sender straight to the final receiver.
- `sites`: only when the dependency differs by site.
- `purpose`: one line an operator on shift would understand.
- `evidence`: the file that shows it (`path`, or `<repo>/path` in another repo). One is enough.
- `address`: optional; give it only when the target is not clear from its name, e.g.
  `{"from": "env", "key": "DB_HOST"}`.

Leave out logging, metrics pushes, and calls between this unit's own modules. A service whose
operations cover everything submits `boundaries: []`.

`open_questions`: only what you need from a person to know a dependency exists or what it
connects to.

`deployment.framework` is one of: docker-swarm, docker-compose, kubernetes, systemd, cron, other,
unknown. A config-wired actor started by its parent's launcher uses `other`.

To fix a card, submit again with task id `service_card:<unit id>`.

```json
{"service": "<unit id>", "summary": "...", "repo": "...", "commit": "...",
 "deployment": {"framework": "docker-compose", "name": "...", "file": "stacks/x.yml"},
 "boundaries": [{"direction": "write", "resource": {"kind": "postgres", "name": "replicas", "database": "archive"},
                 "via": null, "purpose": "Records each new replica", "evidence": ["archive/db.py"]}],
 "open_questions": []}
```
