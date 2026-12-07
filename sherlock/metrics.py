"""Sherlock Prometheus metrics, exposed on :9102/metrics by a background
thread server."""

from __future__ import annotations

import logging
import os
from datetime import datetime

from prometheus_client import (
    REGISTRY,
    Counter,
    Gauge,
    Histogram,
    start_http_server,
)
from prometheus_client.core import GaugeMetricFamily

from sherlock.sources import github_tokens, graphs

log = logging.getLogger(__name__)

METRICS_PORT = int(os.environ.get("SHERLOCK_METRICS_PORT", "9102"))
METRICS_ADDR = os.environ.get("SHERLOCK_METRICS_ADDR", "0.0.0.0")

# ── Prometheus metrics ────────────────────────────────────────────────────────

queries_total = Counter(
    "sherlock_queries_total",
    "Total Sherlock questions by outcome.",
    ["query_type", "status"],  # status: success | failed
)

query_duration_seconds = Histogram(
    "sherlock_query_duration_seconds",
    "End-to-end answer duration in seconds.",
    ["query_type"],
    buckets=[1, 2, 5, 10, 20, 30, 60, 120, 300],
)

tokens_input_total = Counter(
    "sherlock_tokens_input_total",
    "Input tokens consumed.",
    ["model"],
)

tokens_output_total = Counter(
    "sherlock_tokens_output_total",
    "Output tokens generated.",
    ["model"],
)

tokens_total = Counter(
    "sherlock_tokens_total",
    "Combined input + output tokens consumed.",
    ["model"],
)

cost_usd_total = Counter(
    "sherlock_cost_usd_total",
    "Cumulative cost in USD.",
    ["model"],
)

cost_per_query_usd = Histogram(
    "sherlock_cost_per_query_usd",
    "Cost distribution per question in USD.",
    ["model"],
    buckets=[0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0],
)

tool_calls_total = Counter(
    "sherlock_tool_calls_total",
    "Tool call outcomes.",
    ["tool_name", "status"],  # status: success | failed
)

tool_call_duration_seconds = Histogram(
    "sherlock_tool_call_duration_seconds",
    "Individual tool call latency.",
    ["tool_name"],
    buckets=[0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10],
)

inflight_requests = Gauge(
    "sherlock_inflight_requests",
    "Requests currently being processed, from request start to stream "
    "completion — includes session setup, lock wait, model calls, tool "
    "execution, and guardrail sanitization for the whole turn.",
    ["query_type"],
)

ttfb_seconds = Histogram(
    "sherlock_ttfb_seconds",
    "Time from an Anthropic API call starting to its first content token "
    "arriving. Measured per model call (so a multi-turn tool-calling "
    "question contributes one sample per turn), isolating actual "
    "model 'thinking' latency from session setup, tool execution, and "
    "guardrail sanitization — none of which happen before this fires.",
    ["model"],
    buckets=[0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30],
)


class _SourcesCollector:
    """Team graphs and GitHub tokens, read from sources/ at scrape time."""

    def collect(self):
        current = GaugeMetricFamily(
            "sherlock_team_graph_current",
            "1 if the team's latest graph is merged; 0 if its last good copy is used or it is left out.",
            labels=["team"],
        )
        for name, st in graphs.team_status().items():
            current.add_metric([name], 1 if st.get("state") == "current" else 0)
        yield current

        works = GaugeMetricFamily(
            "sherlock_github_token_works", "1 if GitHub last accepted the token, 0 if it refused it.", labels=["token"],
        )
        expiry = GaugeMetricFamily(
            "sherlock_github_token_expiry_timestamp_seconds", "When the token expires, if GitHub said.", labels=["token"],
        )
        for name, st in github_tokens.status().items():
            if st["works"] is not None:
                works.add_metric([name], 1 if st["works"] else 0)
            if st["expires"]:
                try:
                    when = datetime.strptime(st["expires"].replace(" UTC", " +0000"), "%Y-%m-%d %H:%M:%S %z")
                except ValueError:
                    continue
                expiry.add_metric([name], when.timestamp())
        yield works
        yield expiry


REGISTRY.register(_SourcesCollector())


_QUERY_TYPES = ["chat", "reply"]
_INFLIGHT_QUERY_TYPES = ["chat", "reply"]
_STATUSES = ["success", "failed"]
_MODELS = ["claude-sonnet-5-5", "claude-sonnet-4-6", "claude-opus-4-7", "claude-haiku-4-5-20251001"]


def _init_label_combinations() -> None:
    """Pre-initialize all label combinations so Prometheus emits samples on startup.

    prometheus_client only emits sample lines after the first inc()/observe().
    Without this, stat panels show no data until the first question runs.
    """
    for qt in _QUERY_TYPES:
        for st in _STATUSES:
            queries_total.labels(query_type=qt, status=st)
        query_duration_seconds.labels(query_type=qt)
    for qt in _INFLIGHT_QUERY_TYPES:
        inflight_requests.labels(query_type=qt).set(0)
    for model in _MODELS:
        tokens_input_total.labels(model=model)
        tokens_output_total.labels(model=model)
        tokens_total.labels(model=model)
        cost_usd_total.labels(model=model)
        cost_per_query_usd.labels(model=model)
        ttfb_seconds.labels(model=model)


def start_metrics_server() -> None:
    """Start the Prometheus metrics HTTP server in a background thread."""
    _init_label_combinations()
    try:
        start_http_server(METRICS_PORT, addr=METRICS_ADDR)
        log.info("sherlock metrics listening on %s:%d", METRICS_ADDR, METRICS_PORT)
    except Exception:
        log.exception("failed to start metrics server")


# ── Per-question usage ────────────────────────────────────────────────────────

def record_usage(
    model: str,
    duration_ms: int,
    ok: bool,
    tokens_input: int,
    tokens_output: int,
    cost_usd: float,
    query_type: str = "chat",
) -> None:
    """Count one question's tokens, cost and outcome. The values are this
    question's share, not the conversation's running total, so summing the
    counters over time gives what was actually spent."""
    queries_total.labels(query_type=query_type, status="success" if ok else "failed").inc()
    query_duration_seconds.labels(query_type=query_type).observe(duration_ms / 1000)
    tokens_input_total.labels(model=model).inc(tokens_input)
    tokens_output_total.labels(model=model).inc(tokens_output)
    tokens_total.labels(model=model).inc(tokens_input + tokens_output)
    cost_usd_total.labels(model=model).inc(cost_usd)
    cost_per_query_usd.labels(model=model).observe(cost_usd)
