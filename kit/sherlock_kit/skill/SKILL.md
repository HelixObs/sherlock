---
name: sherlock-kit-study
description: Study an instrument's repositories into a system graph for Sherlock. Use when the user asks to study, map or onboard repositories, a subsystem or an org for Sherlock, or to continue a study.
---

# Studying repositories for Sherlock

The kit runs the study and decides what to look at next. You do the reading. Work through its
tasks one at a time until it says the study is done.

## Tools

Use the `sherlock-kit` MCP tools if they are available (`status`, `next_task`, `submit`, `answer`,
`export`). Otherwise use the CLI the same way:

- `sherlock-kit next` prints the next task as JSON.
- `sherlock-kit submit <task_id> <file.json>` submits a result (`-` reads stdin).
- `sherlock-kit answer <question_id> "<text>"` records the user's answer.
- `sherlock-kit status`, `sherlock-kit export`.

## The loop

1. Call `next_task`. Read its `instructions` and `context`.
2. Do the task: read the code in the checkout paths it gives, with your own tools.
3. Submit the JSON the instructions describe, using the task's `id` field (e.g. `list_units:units`),
   not its `type`.
4. If `submit` returns errors, fix exactly what they say and submit again. `warnings` are worth
   a look but do not block.
5. Repeat until the task type is `done`, then run `export` and tell the user what was written.

## Rules

- Every dependency needs evidence: the file that shows it. Never cite a file you did not read.
- Record dependencies, not detail: what each unit reads, writes, calls and serves, and where it
  runs. Leave line numbers, config provenance and code review out.
- Record names of secrets (variables, keys), never their values. Network addresses are fine in
  cards (the kit redacts them on export); never put them in your messages to the user.
- Prefer reading code to guessing from names. If code and docs disagree, trust code and say so.
- `ask_human` tasks: ask the user the question in plain words, then call `answer` with their reply.
- Do not change any repository while studying. The only writes are `submit` and `export`.
- Keep the user posted with one short line per task: what you are on and what you found.
