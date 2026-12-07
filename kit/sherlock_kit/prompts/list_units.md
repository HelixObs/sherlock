# Task: list the units that run

You are studying one repository (sometimes a few). List the things in it that run: services,
workers, web apps and scheduled jobs a person would name when talking about the system.

`context.deployables` is what the static scan found that can run here: compose services,
Dockerfiles, k8s objects, systemd units, crontab jobs, pipeline configs and console scripts.
`context.deployed_from_deploy_repos` lists compose services in other repos that run an image this
repo builds (`context.images_built`); they are usually the copy actually deployed, so include
them, citing their `evidence` as given.

- A unit's code or job definition lives in this repo. In a deploy repo (stacks, inventories,
  crontabs), the units are the jobs defined there: cron jobs, scripts, services built from a
  Dockerfile in this repo. A service that only runs an image built in another repo belongs to
  that repo's study; leave it out here. Third-party infrastructure (databases, brokers,
  exporters, proxies) is not a unit; databases appear later as resources.
- One unit per distinct job. Copies of the same job at several sites are ONE unit; list the
  sites in `instances`.
- `kind`: `service` (long-running program or stack), `operation` (one job inside a service: a
  daemon, worker, stage), `web-app` (opened in a browser), `cron` (scheduled job).
- An operation's `part_of` is its service's id. Ids are lowercase-kebab-case.
- When a service wires its workers in config or a launcher (actors, stages, steps listed in
  YAML or started by a launch script), each configured worker is an `operation`, with its
  config file in `deployables`.
- A server (web app, API, Django project) is ONE unit. Its routes, blueprints and apps are
  endpoints, not units; they appear later as `serve` boundaries on the server's card.
- Leave out tests, examples and local development stacks.
- Code that looks dead (nothing deploys it, or the repo says it was replaced) still gets listed,
  with `status: "obsolete"` and `status_note` quoting where the repo says so. If you only
  suspect it, leave it active; the user can retire it later.
- `deployables`: the `evidence` of each deployable the unit groups, as given, or a file path.
- `summary`: one sentence an operator on shift would understand.

Submit:

```json
{"units": [{"id": "...", "name": "...", "kind": "operation", "summary": "...", "repo": "...",
            "deployables": ["stacks/daemon-compose.yml"], "command": "...", "part_of": "...",
            "instances": ["site-a", "site-b"]}]}
```
