# Task: close the gaps in the graph

Linking the cards left gaps. `context.gaps` maps each gap id to what is missing: a call to an
unknown service, a path with no known storage, something written that nobody reads, read
that nobody writes, or a target whose address comes from a setting nothing in the study sets
(`unset_address`). For that last one, look for where the setting is given (a deploy repo, an env
file, a host's config); if you find it, cite it in `note` and say `fixed`, resubmitting the card if
the target was wrong. If it is set outside the repos, say `ask_human`: only a person can confirm it. `more_after_this` says how many come in the next batch.

Spend about a minute on each. Where present, `org_search` is an org-wide code search the kit
already ran; `outside_study` hits are in repos this study does not include, often the other end.
Read them with `gh api repos/<org>/<repo>/contents/<path> -H "Accept: application/vnd.github.raw"`.
If the answer is not quick to find, say `external` with your best description, or `ask_human`.
The big join across repos closes many of these later.

Resolutions:

- `fixed`: resubmit the affected service cards in full under `cards`.
- `external`: the other end is outside this repo (another repo, a person, an outside system);
  say what it is in `note`.
- `manual`: a person fills or runs it by hand.
- `ask_human`: put the question in `question`.
- `ignore`: not a real gap (a final output, a data file shipped in the repo); say why.

Resolve every gap listed, in one submission:

```json
{"resolutions": {
  "no-reader:queue-x": {"resolution": "external", "note": "read by the archiver in repo y"},
  "unresolved-path:path-data": {"resolution": "ignore", "note": "config data in the repo"}}}
```
