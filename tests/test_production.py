"""Production protection: API keys, rate limits, concurrency and budget caps, metrics, headers."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from bill_extractor.api import app
from bill_extractor.config import Settings, get_settings
from bill_extractor.guard import (
    ApiKeys,
    ConcurrencyLimit,
    DailyBudget,
    RateLimiter,
    ServerBusyError,
    key_id,
    presented_key,
)
from bill_extractor.schema import ExtractionMeta

KEY = "test-key-0123456789abcdefghij"
OTHER_KEY = "other-key-0123456789abcdefghij"
SAMPLE = Path(__file__).parents[1] / "bill_extractor" / "static" / "samples" / "bill_000.pdf"


@pytest.fixture
def make_client(monkeypatch):
    """Start the app with extra environment variables; mock backend, no .env influence."""
    clients = []

    def start(**env):
        monkeypatch.setenv("BILLX_BACKEND", "mock")
        for name, value in env.items():
            monkeypatch.setenv(name, str(value))
        get_settings.cache_clear()
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield start
    for client in clients:
        client.__exit__(None, None, None)
    get_settings.cache_clear()


def upload(client, headers=None):
    return client.post(
        "/v1/bills/extract",
        files={"file": ("bill.pdf", SAMPLE.read_bytes(), "application/pdf")},
        headers=headers or {},
    )


def bearer(key=KEY):
    return {"Authorization": f"Bearer {key}"}


# ---------------------------------------------------------------- API keys


def test_api_is_open_without_keys(make_client):
    client = make_client()
    assert client.get("/health").json()["auth_required"] is False
    assert upload(client).status_code == 200


def test_extract_needs_a_key_when_keys_are_set(make_client):
    client = make_client(BILLX_API_KEYS=KEY)
    response = upload(client)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.headers["X-Request-ID"]
    assert "API key" in response.json()["detail"]


@pytest.mark.parametrize(
    "headers",
    [bearer(), {"Authorization": f"bearer {KEY}"}, {"X-API-Key": KEY}, bearer(OTHER_KEY)],
)
def test_accepted_key_forms(make_client, headers):
    client = make_client(BILLX_API_KEYS=f"{KEY}, {OTHER_KEY}")
    assert upload(client, headers).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        bearer("wrong-key-0123456789abcdefghij"),
        {"Authorization": KEY},  # no scheme
        {"Authorization": f"Basic {KEY}"},
        {"X-API-Key": ""},
        bearer(KEY[:-1]),
    ],
)
def test_rejected_keys(make_client, headers):
    client = make_client(BILLX_API_KEYS=KEY)
    assert upload(client, headers).status_code == 401


def test_savings_needs_a_key_too(make_client):
    client = make_client(BILLX_API_KEYS=KEY)
    assert client.post("/v1/savings", json={}).status_code == 401
    # With the key it reaches validation, which rejects the empty body.
    assert client.post("/v1/savings", json={}, headers=bearer()).status_code == 422


def test_public_pages_stay_open_with_keys(make_client):
    client = make_client(BILLX_API_KEYS=KEY)
    body = client.get("/health").json()
    assert body["auth_required"] is True
    for path in ("/", "/static/app.js", "/static/samples/bill_000.pdf", "/openapi.json"):
        assert client.get(path).status_code == 200, path


def test_auth_is_checked_before_the_upload_is_read(make_client):
    """An unauthenticated client cannot make the server read a big body."""
    client = make_client(BILLX_API_KEYS=KEY, BILLX_MAX_UPLOAD_MB=1)
    big = b"%PDF" + b"0" * (2 * 1024 * 1024)
    response = client.post(
        "/v1/bills/extract", files={"file": ("bill.pdf", big, "application/pdf")}
    )
    assert response.status_code == 401


def test_openapi_documents_both_key_forms(make_client):
    client = make_client()
    spec = client.get("/openapi.json").json()
    schemes = spec["components"]["securitySchemes"]
    assert {s["type"] for s in schemes.values()} == {"http", "apiKey"}
    assert spec["paths"]["/v1/bills/extract"]["post"]["security"]
    assert "429" in spec["paths"]["/v1/bills/extract"]["post"]["responses"]


def test_short_keys_are_refused_at_startup():
    with pytest.raises(ValidationError, match="at least 24 characters"):
        Settings(BILLX_API_KEYS=f"{KEY},short")


def test_key_parsing_helpers():
    assert presented_key({"authorization": f"Bearer  {KEY} "}) == KEY
    assert presented_key({"x-api-key": f" {KEY}"}) == KEY
    assert presented_key({}) is None
    keys = ApiKeys([KEY, OTHER_KEY])
    assert keys.identify(OTHER_KEY) == key_id(OTHER_KEY)
    assert keys.identify("nope") is None
    assert keys.identify(None) is None
    assert not ApiKeys([]).enabled
    # The id is a hash prefix: safe to log, never the key itself.
    assert KEY not in key_id(KEY) and key_id(KEY).startswith("key_")


def test_the_key_is_never_logged(make_client, caplog):
    client = make_client(BILLX_API_KEYS=KEY)
    upload(client, bearer())
    upload(client, bearer("wrong-key-0123456789abcdefghij"))
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert key_id(KEY) in logged
    assert KEY not in logged and "wrong-key" not in logged


# ---------------------------------------------------------------- rate limits


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_minute_limit_slides():
    clock = FakeClock()
    limiter = RateLimiter(per_minute=2, per_day=0, clock=clock)
    assert limiter.hit("a").remaining == 1
    clock.now += 10
    assert limiter.hit("a").remaining == 0
    refused = limiter.hit("a")
    assert not refused.allowed and refused.window == "minute"
    assert refused.retry_after == 50  # the first request ages out 60 s after it was made
    assert limiter.hit("b").allowed  # clients are counted separately
    clock.now += 50
    assert limiter.hit("a").allowed


def test_day_limit():
    clock = FakeClock()
    limiter = RateLimiter(per_minute=0, per_day=3, clock=clock)
    for _ in range(3):
        assert limiter.hit("a").allowed
        clock.now += 3600
    refused = limiter.hit("a")
    assert refused.window == "day"
    assert refused.retry_after == 86_400 - 3 * 3600
    clock.now += refused.retry_after
    assert limiter.hit("a").allowed


def test_refused_requests_do_not_count():
    clock = FakeClock()
    limiter = RateLimiter(per_minute=1, per_day=0, clock=clock)
    limiter.hit("a")
    for _ in range(5):
        assert not limiter.hit("a").allowed
    clock.now += 60
    assert limiter.hit("a").allowed


def test_idle_clients_are_swept():
    clock = FakeClock()
    limiter = RateLimiter(per_minute=5, per_day=0, clock=clock)
    for i in range(100):
        limiter.hit(f"ip:{i}")
    assert len(limiter) == 100
    clock.now += 120
    limiter.hit("ip:new")
    assert len(limiter) == 1


def test_limits_off():
    limiter = RateLimiter(per_minute=0, per_day=0)
    assert all(limiter.hit("a").allowed for _ in range(1000))
    assert len(limiter) == 0


def test_api_rate_limit(make_client):
    client = make_client(BILLX_RATE_LIMIT_PER_MINUTE=2)
    first = upload(client)
    assert first.headers["X-RateLimit-Limit"] == "2"
    assert first.headers["X-RateLimit-Remaining"] == "1"
    assert upload(client).status_code == 200
    refused = upload(client)
    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) > 0
    assert refused.headers["X-RateLimit-Remaining"] == "0"
    assert "2 per minute" in refused.json()["detail"]
    # Only extraction is rate limited; the cheap endpoints are not.
    assert client.get("/health").status_code == 200


def test_rate_limits_are_per_key(make_client):
    client = make_client(BILLX_API_KEYS=f"{KEY},{OTHER_KEY}", BILLX_RATE_LIMIT_PER_MINUTE=1)
    assert upload(client, bearer()).status_code == 200
    assert upload(client, bearer()).status_code == 429
    assert upload(client, bearer(OTHER_KEY)).status_code == 200


# ---------------------------------------------------------------- concurrency


def test_concurrency_limit_queues_then_refuses():
    async def scenario():
        gate = ConcurrencyLimit(slots=1, wait_s=0.05)
        async with gate.slot():
            assert gate.in_flight == 1
            with pytest.raises(ServerBusyError):
                async with gate.slot():
                    pass
        assert gate.in_flight == 0

        # A waiter gets the slot when it frees up within the wait.
        gate = ConcurrencyLimit(slots=1, wait_s=1)
        order = []

        async def job(name, hold):
            async with gate.slot():
                order.append(name)
                await asyncio.sleep(hold)

        await asyncio.gather(job("a", 0.05), job("b", 0))
        assert order == ["a", "b"]

    asyncio.run(scenario())


def test_api_answers_503_when_every_slot_is_busy(make_client):
    client = make_client(BILLX_QUEUE_TIMEOUT_S=0)
    gate = app.state.guard.concurrency

    async def hold_all():
        for _ in range(gate.slots):
            await gate._sem.acquire()

    client.portal.call(hold_all)
    try:
        response = upload(client)
    finally:
        for _ in range(gate.slots):
            gate._sem.release()
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert upload(client).status_code == 200


# ---------------------------------------------------------------- daily budget


def test_budget_resets_at_utc_midnight():
    now = [datetime(2026, 12, 16, 23, 59, 0, tzinfo=UTC)]
    budget = DailyBudget(1.0, now=lambda: now[0])
    budget.add(0.6)
    assert not budget.exhausted
    budget.add(0.5)
    assert budget.exhausted
    assert budget.seconds_until_reset() == 60
    now[0] += timedelta(minutes=2)
    assert not budget.exhausted and budget.spent_usd == 0


def test_no_budget_means_no_limit():
    budget = DailyBudget(0)
    budget.add(1_000_000)
    assert not budget.exhausted


def test_api_stops_extracting_when_the_budget_is_spent(make_client):
    client = make_client(BILLX_DAILY_BUDGET_USD=0.5)
    assert upload(client).status_code == 200  # the mock model costs nothing
    app.state.guard.budget.add(0.5)
    refused = upload(client)
    assert refused.status_code == 503
    assert "budget" in refused.json()["detail"]
    assert int(refused.headers["Retry-After"]) > 0


def test_extraction_cost_is_charged_to_the_budget(make_client, monkeypatch):
    client = make_client(BILLX_DAILY_BUDGET_USD=1)
    backend = app.state.extractor.backend
    monkeypatch.setattr(backend, "model", "claude-haiku-5-5")

    real_extract = app.state.extractor.extract

    async def priced_extract(data, request_id=None):
        result = await real_extract(data, request_id=request_id)
        result.meta = ExtractionMeta(
            **{**result.meta.model_dump(), "input_tokens": 2_000_000, "output_tokens": 0}
        )
        return result

    monkeypatch.setattr(app.state.extractor, "extract", priced_extract)
    assert upload(client).status_code == 200
    # 2M input tokens at $0.10 per million.
    assert app.state.guard.budget.spent_usd == pytest.approx(0.20)
    assert "billx_model_cost_usd_total 0.2" in client.get("/metrics").text


# ---------------------------------------------------------------- metrics


def test_metrics_count_requests_and_outcomes(make_client):
    client = make_client()
    upload(client)
    client.post("/v1/bills/extract", files={"file": ("bill.pdf", b"not a pdf", "application/pdf")})
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    text = response.text
    assert 'billx_extractions_total{outcome="ok"} 1.0' in text
    assert 'billx_extractions_total{outcome="rejected_file"} 1.0' in text
    assert (
        'billx_http_requests_total{method="POST",route="/v1/bills/extract",status="415"} 1.0'
        in text
    )
    assert 'billx_build_info{backend="mock",model="mock-demo"' in text
    assert "billx_extraction_duration_seconds_count 1.0" in text
    assert "billx_extractions_in_flight 0.0" in text
    assert "_created" not in text


def test_metrics_label_refusals_by_route_not_raw_path(make_client):
    client = make_client(BILLX_API_KEYS=KEY)
    upload(client)
    client.get("/static/samples/bill_001.png")
    client.get("/no/such/page")
    text = client.get("/metrics", headers=bearer()).text
    assert 'route="/v1/bills/extract",status="401"' in text
    assert 'route="/static",status="200"' in text
    assert 'route="unmatched",status="404"' in text
    assert "billx_auth_failures_total 1.0" in text
    assert "/no/such/page" not in text


def test_failed_checks_are_counted(make_client):
    client = make_client()
    fault = SAMPLE.with_name("bill_011_fault.pdf").read_bytes()
    client.post("/v1/bills/extract", files={"file": ("f.pdf", fault, "application/pdf")})
    text = client.get("/metrics").text
    assert 'billx_extractions_total{outcome="needs_review"} 1.0' in text
    assert 'billx_check_failures_total{check="readings_match_consumption"} 1.0' in text


def test_metrics_access(make_client):
    client = make_client(BILLX_API_KEYS=KEY)
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers=bearer()).status_code == 200

    client = make_client(BILLX_API_KEYS=KEY, BILLX_METRICS_TOKEN="scrape-token")
    assert client.get("/metrics", headers=bearer()).status_code == 401
    assert client.get("/metrics", headers=bearer("scrape-token")).status_code == 200


def test_metrics_are_per_app_instance(make_client):
    first = make_client()
    upload(first)
    first.__exit__(None, None, None)
    second = make_client()
    assert 'outcome="ok"' not in second.get("/metrics").text


# ---------------------------------------------------------------- security headers


def test_security_headers_everywhere(make_client):
    client = make_client(BILLX_API_KEYS=KEY)
    for path in ("/", "/health", "/static/app.js", "/no/such/page"):
        headers = client.get(path).headers
        assert headers["X-Content-Type-Options"] == "nosniff", path
        assert headers["X-Frame-Options"] == "DENY", path
        assert headers["Referrer-Policy"] == "no-referrer", path
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"], path
        assert "server" not in headers or "uvicorn" not in headers["server"]
    # Refusals from the protection middleware get them too.
    assert upload(client).headers["X-Frame-Options"] == "DENY"


def test_ui_policy_forbids_inline_script(make_client):
    client = make_client()
    csp = client.get("/").headers["Content-Security-Policy"]
    script_src = next(d for d in csp.split("; ") if d.startswith("script-src"))
    assert script_src == "script-src 'self'"
    html = client.get("/").text
    assert "<script>" not in html and '<script src="/static/app.js">' in html
    assert not re.search(r"\son[a-z]+\s*=", html)  # no inline event handlers either
    assert client.get("/health").headers["Content-Security-Policy"].startswith("default-src 'none'")
    assert "cdn.jsdelivr.net" in client.get("/docs").headers["Content-Security-Policy"]


def test_hsts_only_over_https(make_client):
    client = make_client()
    assert "Strict-Transport-Security" not in client.get("/health").headers
    # In production uvicorn's --proxy-headers turns X-Forwarded-Proto into the scheme; the
    # test client sets the scheme directly.
    secure = TestClient(app, base_url="https://testserver")
    assert "max-age=" in secure.get("/health").headers["Strict-Transport-Security"]


def test_cors_lets_browsers_send_keys(monkeypatch):
    """CORS is configured at import time, so check the middleware's options directly."""
    import importlib

    import bill_extractor.api as api_module

    monkeypatch.setenv("BILLX_CORS_ORIGINS", "https://app.example.com")
    get_settings.cache_clear()
    module = importlib.reload(api_module)
    try:
        with TestClient(module.app) as client:
            preflight = client.options(
                "/v1/bills/extract",
                headers={
                    "Origin": "https://app.example.com",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization,x-api-key",
                },
            )
            assert preflight.status_code == 200
            allowed = preflight.headers["access-control-allow-headers"].lower()
            assert "authorization" in allowed and "x-api-key" in allowed
            refused = client.post(
                "/v1/savings", json={}, headers={"Origin": "https://app.example.com"}
            )
            assert refused.headers["access-control-allow-origin"] == "https://app.example.com"
            assert "Retry-After" in refused.headers["access-control-expose-headers"]
    finally:
        monkeypatch.delenv("BILLX_CORS_ORIGINS")
        get_settings.cache_clear()
        importlib.reload(api_module)
