# Task: where things run

Say which host, cluster or site each unit (and each database or storage, where you can tell)
runs on. That is all: no more detail than a host or site.

`context.units` lists each unit's deployables (swarm `constraints`, `replicas`, `global`,
`deploy_section`, `network_mode`) and `copies_in_deploy_repos`. A compose `deploy:` section does
not by itself mean Swarm; check how the file is deployed. `context.deploy_repos` gives deploy
checkouts and their READMEs; read the ones that mention these units.

- `nodes`: each site, cluster or host you place something on, with `kind` (`site`, `cluster`,
  `host`), `runs_on` (a host's cluster or site, a cluster's site) and a short `summary`. Ids are
  the names people use, lowercase-kebab-case. No IP addresses.
- `placements`: one per unit or resource you can place. Operations inherit their service's
  placement; list them only if they differ.
- `evidence`: the file that shows it (`<repo>/path`).
- `open_questions`: only where a person must say where something runs.

```json
{"nodes": [{"id": "analysis-cluster", "name": "Analysis cluster", "kind": "cluster", "runs_on": "main-site",
            "summary": "Docker Swarm that runs most backends", "evidence": ["deploy-repo/stacks/README.md"]}],
 "placements": [{"node": "my-service", "runs_on": "analysis-cluster", "note": null,
                 "evidence": ["deploy-repo/stacks/README.md"]}],
 "open_questions": []}
```
