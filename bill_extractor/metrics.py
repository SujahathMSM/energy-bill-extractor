"""Prometheus metrics, served at GET /metrics.

What to alert on (see DEPLOY.md): the rate of 5xx responses, p95 extraction latency, the
share of extractions that need review (a sudden rise means the model or bill layouts have
changed), and spend per day against BILLX_DAILY_BUDGET_USD.

Labels never carry anything from the bill or the client: routes are path templates, and
outcomes and check names come from fixed lists.
"""

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    disable_created_metrics,
    generate_latest,
)

from . import __version__

# The *_created series double the output and no dashboard here uses them.
disable_created_metrics()

HTTP_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 90, 120)
EXTRACTION_BUCKETS = (0.5, 1, 2, 3, 5, 8, 13, 20, 30, 45, 60, 90, 120)


class Metrics:
    """One registry per app instance, so tests can start the app many times."""

    content_type = CONTENT_TYPE_LATEST

    def __init__(self) -> None:
        r = self.registry = CollectorRegistry()
        self.info = Gauge(
            "billx_build_info",
            "Version and model in use.",
            ["version", "backend", "model"],
            registry=r,
        )
        self.http_requests = Counter(
            "billx_http_requests",
            "HTTP requests by route template and status.",
            ["method", "route", "status"],
            registry=r,
        )
        self.http_duration = Histogram(
            "billx_http_request_duration_seconds",
            "HTTP request duration.",
            ["method", "route"],
            buckets=HTTP_BUCKETS,
            registry=r,
        )
        self.extractions = Counter(
            "billx_extractions",
            "Extraction requests by outcome: ok, needs_review, rejected_file, schema_error, "
            "timeout, provider_busy, provider_error, overloaded, error.",
            ["outcome"],
            registry=r,
        )
        self.extraction_duration = Histogram(
            "billx_extraction_duration_seconds",
            "Time from upload received to answer, for successful extractions.",
            buckets=EXTRACTION_BUCKETS,
            registry=r,
        )
        self.repair_attempts = Counter(
            "billx_repair_attempts",
            "Model calls beyond the first, made to repair invalid or off-schema replies.",
            registry=r,
        )
        self.check_failures = Counter(
            "billx_check_failures",
            "Failed plausibility checks, by check name.",
            ["check"],
            registry=r,
        )
        self.tokens = Counter("billx_model_tokens", "Model tokens used.", ["direction"], registry=r)
        self.cost = Counter(
            "billx_model_cost_usd", "Estimated model spend in US dollars.", registry=r
        )
        self.rate_limited = Counter(
            "billx_rate_limited", "Requests refused by a rate limit.", ["window"], registry=r
        )
        self.auth_failures = Counter(
            "billx_auth_failures",
            "Requests refused for a missing or wrong API key.",
            registry=r,
        )
        self.budget_refusals = Counter(
            "billx_budget_refusals",
            "Extractions refused because the daily budget was spent.",
            registry=r,
        )
        self.in_flight = Gauge(
            "billx_extractions_in_flight", "Extractions holding a model-call slot.", registry=r
        )
        self.budget_spent = Gauge(
            "billx_budget_spent_usd", "Estimated model spend so far today (UTC).", registry=r
        )
        self.budget_limit = Gauge(
            "billx_budget_limit_usd", "BILLX_DAILY_BUDGET_USD; 0 means no limit.", registry=r
        )

    def bind(self, *, backend: str, model: str, guard) -> None:
        """Gauges that read live state instead of being set on each request."""
        self.info.labels(__version__, backend, model).set(1)
        self.in_flight.set_function(lambda: guard.concurrency.in_flight)
        self.budget_spent.set_function(lambda: guard.budget.spent_usd)
        self.budget_limit.set(guard.budget.limit_usd)

    def record_tokens(self, input_tokens: int, output_tokens: int, cost_usd: float | None):
        if input_tokens:
            self.tokens.labels("input").inc(input_tokens)
        if output_tokens:
            self.tokens.labels("output").inc(output_tokens)
        if cost_usd:
            self.cost.inc(cost_usd)

    def render(self) -> bytes:
        return generate_latest(self.registry)
