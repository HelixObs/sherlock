"""Cards: what the agent submits and the kit validates. The graph is built from them."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

ResourceKind = Literal[
    "postgres", "mongo", "mysql", "sqlite", "redis", "queue", "http", "grpc",
    "s3", "object-store", "path", "socket", "smtp", "slack", "other",
]
Direction = Literal["read", "write", "delete", "requires", "serve", "call"]
AddressFrom = Literal["env", "config", "param", "constant", "cli", "unknown"]

_EVIDENCE = re.compile(r"^[^#\s]+(#L\d+(-L?\d+)?)?$")


def _check_evidence(v: list[str]) -> list[str]:
    if not v:
        raise ValueError("at least one evidence entry (a file path) is required")
    for e in v:
        if not _EVIDENCE.match(e):
            raise ValueError(f"evidence must be a file path like 'path/to/file.py', got {e!r}")
    return v


class Resource(BaseModel):
    kind: ResourceKind
    name: str = Field(description="table, collection, queue name, bucket, path pattern; for http/grpc the target service only")
    database: str | None = Field(None, description="database name; for a queue, the service that hosts it (e.g. queue-broker)")
    route: str | None = Field(None, description="for http/grpc: the route, e.g. /v1/events/{id}")


class Address(BaseModel):
    from_: AddressFrom = Field(alias="from")
    key: str | None = Field(None, description="env var, config key or parameter name; never a secret value")

    model_config = {"populate_by_name": True}


class Effect(BaseModel):
    direction: Direction
    resource: Resource
    address: "Address | None" = None


class Boundary(BaseModel):
    direction: Direction
    resource: Resource
    via: str | None = Field(None, description="library function the call goes through, e.g. events_db.store_event")
    address: Address | None = None
    purpose: str
    sites: list[str] = Field([], description="only where this edge applies, when it differs by site (e.g. direct DB at one site, HTTP elsewhere)")
    relays_to: str | None = Field(None, description="for a read by a router/forwarder: the queue it forwards these messages to")
    evidence: list[str]

    _ev = field_validator("evidence")(classmethod(lambda cls, v: _check_evidence(v)))


class LibraryFunction(BaseModel):
    name: str
    effects: list[Effect]
    address: Address | None = None
    evidence: list[str]

    _ev = field_validator("evidence")(classmethod(lambda cls, v: _check_evidence(v)))


class LibraryCard(BaseModel):
    library: str
    repo: str
    commit: str
    functions: list[LibraryFunction]
    notes: str | None = None


class ConfigKey(BaseModel):
    value_from: str | None = Field(None, description="file#L<line> where the value is set")
    value: str | None = Field(None, description="non-secret value, e.g. a hostname or path")
    secret: bool = False


class Deployment(BaseModel):
    framework: Literal["docker-swarm", "docker-compose", "kubernetes", "systemd", "cron", "other", "unknown"]
    name: str | None = None
    file: str | None = None


class Unit(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    name: str
    kind: Literal["service", "operation", "web-app", "cron"]
    summary: str
    repo: str
    deployables: list[str] = Field(description="evidence of the deployables this unit groups, e.g. stacks/daemon-compose.yml#L12")
    command: str | None = None
    part_of: str | None = Field(None, description="for an operation, its service id; for a service, its subsystem")
    instances: list[str] = Field([], description="where copies run, e.g. sites north, south, east")
    status: Literal["active", "obsolete"] = "active"
    status_note: str | None = Field(None, description="for an obsolete unit: who said so, and what replaced it")


class UnitList(BaseModel):
    units: list[Unit]


class GapResolution(BaseModel):
    resolution: Literal["fixed", "external", "manual", "ask_human", "ignore"]
    note: str = ""
    cards: list["ServiceCard"] = []
    question: str | None = None


class PlacementNode(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    name: str
    kind: Literal["site", "cluster", "host"]
    runs_on: str | None = Field(None, description="a host's cluster or site, a cluster's site; none for a site")
    summary: str
    evidence: list[str]

    _ev = field_validator("evidence")(classmethod(lambda cls, v: _check_evidence(v)))


class Placement(BaseModel):
    node: str = Field(description="a unit id, or a resource node id such as a database")
    runs_on: str
    note: str | None = None
    evidence: list[str]

    _ev = field_validator("evidence")(classmethod(lambda cls, v: _check_evidence(v)))


class PlacementCard(BaseModel):
    nodes: list[PlacementNode]
    placements: list[Placement]
    open_questions: list[str] = []


class ServiceCard(BaseModel):
    service: str
    summary: str
    repo: str
    commit: str
    entrypoints: list[str] = []
    deployment: Deployment | None = None
    part_of: str | None = None
    built_with: list[str] = []
    boundaries: list[Boundary]
    config: dict[str, ConfigKey] = {}
    open_questions: list[str] = []

    @field_validator("config")
    @classmethod
    def _no_secret_values(cls, v: dict[str, ConfigKey]) -> dict[str, ConfigKey]:
        for k, c in v.items():
            if c.secret and c.value:
                raise ValueError(f"config {k} is marked secret; record the name only, not its value")
        return v


class GapBatch(BaseModel):
    resolutions: dict[str, GapResolution] = Field(description="gap id -> resolution, for the gaps in this task")


GapResolution.model_rebuild()
GapBatch.model_rebuild()
