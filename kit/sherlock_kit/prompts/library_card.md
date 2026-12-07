# Task: describe a shared library's effects

`context.functions_called` gives, per function, how often the subsystem calls it and up to five
call sites.

`context.library` is an in-house library. `context.functions_called` lists the functions the
subsystem's code calls in it, with call sites. Describe each one's effects on the outside world,
so that every caller can be resolved without reading the library again.

For each function:

- Follow it into the library (`context.checkout`) until you reach the I/O: an HTTP request,
  a database query, a file or path operation, a queue, a subprocess.
  `context.candidate_sites` lists the library's boundary sites to start from.
- `effects`: one entry per resource it touches, with `direction` (`read`, `write`, `delete`,
  `call` for an HTTP/gRPC request to another service) and `resource` (see Resources below).
  A queue client's deposit is a `write` to the queue, a withdraw a `read`.
- `address`: where the target's address comes from: `env` with the variable name, `param` with
  the parameter name the caller passes, `config` with the key, or `constant`. If a parameter has
  a default address, name the default in `key`, so callers that pass nothing resolve to it. When effects of
  one function get their addresses from different places, put `address` on each effect.
- `evidence`: the file in the library repo that does the I/O (a path; no line number needed).
- Group functions that share one effect only if they are thin wrappers of each other.
- A function with no outside effect still gets an entry with `effects: []` and evidence for
  its definition.
Resources:

`resource.kind` is one of: `postgres`, `mongo`, `mysql`, `sqlite`, `redis` (databases; `name` is
the table or collection, `database` the database), `queue` (any work or message queue: job
buckets, RabbitMQ, Kafka, ZeroMQ; `name` is the exact queue or bucket name, one resource per
distinct name, so do not merge `deleter-north` and `deleter-south` into a pattern), `http` and
`grpc` (`name` is the target service ONLY, e.g. `event-api`, and `route` holds the route),
`s3` or `object-store` (`name` is the bucket or namespace), `path` (`name` is the container
path or pattern), `socket`, `smtp`, `slack`, `other`.

Name each external service the same way every time, in every card: one bare name per service.

- Never record a secret value. Names of variables only.

Submit:

```json
{"library": "...", "repo": "...", "commit": "...",
 "functions": [{"name": "events_client.api.Events.get_event",
                "effects": [{"direction": "call", "resource": {"kind": "http", "name": "event-api", "route": "/v1/events/{id}"}}],
                "address": {"from": "param", "key": "base_url"},
                "evidence": ["events_client/api.py"]}]}
```
