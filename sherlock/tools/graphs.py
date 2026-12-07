"""explore_systems and find_shared_causes — the site's system graphs.

Backed by sherlock.sources.graphs, which fetches and caches them.
"""

from __future__ import annotations

from sherlock.sources import graphs

DEFINITIONS = [
    {
        "name": "explore_systems",
        "description": (
            "Look up a system in the System Explorer: what it is, "
            "where it runs, what it depends on, what feeds it and what it "
            "feeds, plus its repo, config, logs, runbook and how it is "
            "deployed. Nodes are services, operations (units of work inside "
            "a service), databases, "
            "queues, storage, hosts, clusters and sites. "
            "\n\n"
            "Use it to place an alert or error in the system: which upstream "
            "dependency to check before blaming the service itself, and "
            "which downstream systems a failure will affect. Use it for "
            "\"what is X\", \"where does X run\", \"what depends on X\" and "
            "\"how is X deployed\" questions, alongside search_kb for the "
            "wiki. "
            "\n\n"
            "Link the node's explorer_url (the node in the System Explorer) "
            "or node_url (its file in the graph's repo) when the answer has "
            "one, and cite `sources` when they back a claim. A node with a `review` note has a placeholder "
            "description; say so rather than relying on it. If no node "
            "matches, the result lists every node id: pick the one that "
            "clearly fits and call again, or ask the operator. "
            "\n\n"
            "graph=\"code\" looks in the code graph instead: built from every "
            "production repo's code and reviewed edge by edge, about three "
            "times the size of the explorer. It has what the explorer leaves "
            "out: individual queues, paths and volumes, databases, crons, "
            "and calls between repos. Use it when the explorer has no "
            "matching node or not enough detail. Its node ids differ from "
            "the explorer's; it links node_url instead of explorer_url."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "node": {
                    "type": "string",
                    "description": (
                        "A node id or name, e.g. `ingest-api`, "
                        "`nightly-report`, `db-01`. A partial "
                        "name returns the matching nodes."
                    ),
                },
                "graph": {
                    "type": "string",
                    "enum": ["explorer", "code"],
                    "description": "explorer (default): the System Explorer, the curated map of the systems. code: the reviewed graph built from the code, with more detail.",
                },
            },
            "required": ["node"],
        },
    },
    {
        "name": "find_shared_causes",
        "description": (
            "Given what an operator reports as broken (and, optionally, what "
            "they report as working), walk the System Explorer graph "
            "upstream and rank the systems that could explain the symptoms: "
            "what the broken things depend on, run on or are fed by, "
            "directly or through other systems. A candidate that explains "
            "more symptoms over shorter paths ranks first. Each candidate "
            "comes with the path from every symptom it explains. "
            "\n\n"
            "Use it when the operator describes symptoms in words, "
            "especially when there is more "
            "than one symptom or you cannot see the logs or metrics. Map "
            "each symptom to an explorer node first (explore_systems helps; "
            "ask the operator if it is unclear). Two reports are two "
            "entries, however many nodes each could mean: extra entries "
            "for the same report push shared infrastructure (a cluster, "
            "a host) to the top for the wrong reason. "
            "\n\n"
            "The ranking comes from how the systems are connected, not from "
            "live data. Present the top candidates as suspects, then ask "
            "the operator the one check that best tells the top two apart "
            "— for example whether another system that depends on only one "
            "of them is working. Pass what they confirm is working as "
            "`healthy` on the next call: those nodes drop out, and a "
            "candidate that a working system also relies on is flagged in "
            "also_relied_on_by_healthy."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "symptoms": {
                    "type": "array",
                    "items": {
                        "anyOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}},
                        ],
                    },
                    "description": (
                        "One entry per thing the operator reported as failing, "
                        "slow or missing — never more entries than reports. An "
                        "entry is an explorer node id, or a list of ids when the "
                        "report could mean several nodes (e.g. an operation and "
                        "the service it runs in)."
                    ),
                },
                "healthy": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Explorer node ids the operator has confirmed are working.",
                },
                "graph": {
                    "type": "string",
                    "enum": ["explorer", "code"],
                    "description": "explorer (default) or code; symptom and healthy ids must come from the same graph.",
                },
            },
            "required": ["symptoms"],
        },
    },
]


async def explore_systems(node: str, graph: str = "explorer") -> dict:
    if graph not in graphs.GRAPHS:
        return {"error": f"graph must be one of {', '.join(graphs.GRAPHS)}"}
    g = await graphs.graph(graph)
    if g is None:
        return {"error": "The System Explorer graph could not be loaded. Use search_kb instead."}
    return graphs.describe(g, node)


async def find_shared_causes(symptoms: list[str], healthy: list[str] | None = None, graph: str = "explorer") -> dict:
    if graph not in graphs.GRAPHS:
        return {"error": f"graph must be one of {', '.join(graphs.GRAPHS)}"}
    g = await graphs.graph(graph)
    if g is None:
        return {"error": "The System Explorer graph could not be loaded. Ask the operator what else is affected instead."}
    return graphs.shared_causes(g, symptoms, healthy)


HANDLERS = {"explore_systems": explore_systems, "find_shared_causes": find_shared_causes}
