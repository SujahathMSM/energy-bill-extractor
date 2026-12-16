"""HTTP API."""

import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, Response, Security, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import APIKeyHeader, HTTPBearer
from fastapi.staticfiles import StaticFiles
from starlette.routing import Match

from . import __version__
from .backends import BackendError, BackendRateLimitError, BackendTimeoutError, build_backend
from .config import get_settings
from .extractor import BillExtractor, ExtractionError
from .guard import Guard, ServerBusyError, presented_key
from .metrics import Metrics
from .preprocess import HEIC_SUPPORTED, ImageTooLargeError, UnsupportedFileError
from .pricing import estimate_cost, price_for
from .savings import SavingsEstimate, SavingsRequest, estimate_savings
from .schema import ExtractionResult
from .security import security_headers

log = logging.getLogger("bill_extractor")
STATIC_DIR = Path(__file__).parent / "static"
# Client-supplied request IDs are echoed and logged, so only plain tokens are accepted.
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# Multipart framing around the file; a request bigger than the limit plus this is rejected
# before the body is parsed.
_MULTIPART_OVERHEAD = 64 * 1024
EXTRACT_PATH = "/v1/bills/extract"


def _configure_logging() -> None:
    """Uvicorn configures only its own loggers; give ours a handler too."""
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    _configure_logging()
    settings = get_settings()
    backend = build_backend(settings)
    app.state.settings = settings
    app.state.extractor = BillExtractor(
        backend,
        max_attempts=settings.max_attempts,
        max_pages=settings.max_pages,
        max_side=settings.max_image_side,
        max_megapixels=settings.max_image_megapixels,
        blur_threshold=settings.blur_threshold,
    )
    guard = Guard.from_settings(settings)
    metrics = Metrics()
    metrics.bind(backend=backend.name, model=backend.model, guard=guard)
    app.state.guard = guard
    app.state.metrics = metrics
    log.info("Using backend=%s model=%s", backend.name, backend.model)
    _warn_about_exposure(settings, backend.name, backend.model, guard)
    yield
    await backend.aclose()


def _warn_about_exposure(settings, backend: str, model: str, guard: Guard) -> None:
    """Say loudly at startup when a real model is reachable without protection."""
    if backend == "mock":
        return
    if not guard.keys.enabled:
        log.warning(
            "BILLX_API_KEYS is not set: anyone who can reach this server can spend your "
            "%s credits. Fine on localhost; set keys before exposing it.",
            backend,
        )
    if settings.daily_budget_usd and price_for(model) is None:
        log.warning(
            "BILLX_DAILY_BUDGET_USD is set but %s has no price in pricing.py, so spend "
            "cannot be estimated and the budget will never trip.",
            model,
        )


app = FastAPI(
    title="Energy Bill Extractor",
    version=__version__,
    description=(
        "Upload an electricity bill (PDF or photo) and get tariff and usage fields back, "
        "with plausibility checks that say when a person should review the result."
    ),
    lifespan=lifespan,
)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Shown in /docs (the "Authorize" button). Enforcement happens in `protect_api` below, before
# the upload is read; these only document the two accepted forms.
_bearer = HTTPBearer(
    auto_error=False, description="An API key, when the server sets BILLX_API_KEYS."
)
_api_key_header = APIKeyHeader(
    name="X-API-Key", auto_error=False, description="The same API key, in its own header."
)
API_KEY_SECURITY = [Security(_bearer), Security(_api_key_header)]


def _request_id(request: Request) -> str:
    """The client's X-Request-ID when it is a plain token, else a new one; one per request."""
    existing = getattr(request.state, "request_id", None)
    if existing:
        return existing
    supplied = request.headers.get("x-request-id", "")
    request.state.request_id = supplied if _REQUEST_ID.match(supplied) else uuid.uuid4().hex[:12]
    return request.state.request_id


def _in_words(seconds: int) -> str:
    if seconds < 120:
        return f"{seconds} seconds"
    if seconds < 7200:
        return f"{round(seconds / 60)} minutes"
    return f"{round(seconds / 3600)} hours"


def _refuse(status: int, detail: str, headers: dict[str, str]) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


# Middleware runs outermost-last-added: metrics, then security headers, then CORS, then this.
# So 401/413/429/503 answers from here still get CORS, security headers and a metrics count.
@app.middleware("http")
async def protect_api(request: Request, call_next):
    """API keys, upload size, daily budget and rate limits, all before the body is read."""
    path = request.url.path
    if not path.startswith("/v1/") or request.method == "OPTIONS":
        return await call_next(request)
    guard: Guard = request.app.state.guard
    metrics: Metrics = request.app.state.metrics
    request_id = _request_id(request)
    headers = {"X-Request-ID": request_id}

    client = "ip:" + (request.client.host if request.client else "unknown")
    if guard.keys.enabled:
        kid = guard.keys.identify(presented_key(request.headers))
        if kid is None:
            metrics.auth_failures.inc()
            log.info("request_id=%s refused: missing or unknown API key", request_id)
            return _refuse(
                401,
                'This server needs an API key. Send it as "Authorization: Bearer <key>".',
                {**headers, "WWW-Authenticate": "Bearer"},
            )
        client = kid
    request.state.client = client

    if request.method != "POST" or path != EXTRACT_PATH:
        return await call_next(request)

    # Refuse an upload by its Content-Length before the multipart body is read.
    limit_mb = request.app.state.settings.max_upload_mb
    try:
        length = int(request.headers.get("content-length", "0"))
    except ValueError:
        length = 0
    if length > limit_mb * 1024 * 1024 + _MULTIPART_OVERHEAD:
        return _refuse(413, f"File is larger than {limit_mb:g} MB.", headers)

    if guard.budget.exhausted:
        metrics.budget_refusals.inc()
        wait = guard.budget.seconds_until_reset()
        log.warning("request_id=%s refused: daily budget spent", request_id)
        return _refuse(
            503,
            "This server has used its model budget for today. Extraction resumes at "
            f"midnight UTC, in about {_in_words(wait)}.",
            {**headers, "Retry-After": str(wait)},
        )

    decision = guard.limiter.hit(client)
    if not decision.allowed:
        metrics.rate_limited.labels(decision.window).inc()
        limit = guard.limiter.limits[decision.window]
        per = "minute" if decision.window == "minute" else "24 hours"
        log.info("request_id=%s rate limited client=%s per=%s", request_id, client, per)
        return _refuse(
            429,
            f"Too many extractions: the limit is {limit} per {per}. "
            f"Try again in {_in_words(decision.retry_after)}.",
            {
                **headers,
                "Retry-After": str(decision.retry_after),
                "X-RateLimit-Limit": str(decision.limit),
                "X-RateLimit-Remaining": "0",
            },
        )

    response = await call_next(request)
    if decision.limit:
        response.headers["X-RateLimit-Limit"] = str(decision.limit)
        response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
    return response


# CORS is read at import time (middleware cannot be added once the app has started).
# Default: no origins, i.e. same-origin only; the bundled UI is served by this app.
_cors = get_settings().cors_origin_list
if _cors:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Request-ID"],
        expose_headers=[
            "X-Request-ID",
            "Retry-After",
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
        ],
    )


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    https = request.url.scheme == "https"
    for name, value in security_headers(request.url.path, https).items():
        response.headers.setdefault(name, value)
    return response


def _route_label(request: Request) -> str:
    """The matched path template (/v1/bills/extract), never the raw path: bounded labels."""
    if request.url.path.startswith("/static/"):
        return "/static"
    route = request.scope.get("route")
    if route is None:
        # Refused in middleware before routing (401, 413, 429): match it here instead.
        route = next(
            (r for r in request.app.router.routes if r.matches(request.scope)[0] == Match.FULL),
            None,
        )
    return getattr(route, "path", None) or "unmatched"


@app.middleware("http")
async def record_metrics(request: Request, call_next):
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        metrics: Metrics | None = getattr(request.app.state, "metrics", None)
        if metrics is not None:
            route = _route_label(request)
            metrics.http_requests.labels(request.method, route, str(status)).inc()
            metrics.http_duration.labels(request.method, route).observe(
                time.perf_counter() - started
            )


@app.exception_handler(RequestValidationError)
async def readable_validation_error(request: Request, exc: RequestValidationError):
    """One readable sentence in `detail` (what the UI shows), plus the structured errors."""
    errors = exc.errors()
    if request.url.path == "/v1/bills/extract" and any(
        e.get("loc", ())[-1:] == ("file",) for e in errors
    ):
        detail = 'Attach the bill as a multipart form field named "file".'
    else:
        parts = []
        for error in errors[:5]:
            where = ".".join(str(p) for p in error.get("loc", ()) if p != "body")
            parts.append(f"{where or 'body'}: {error.get('msg')}")
        detail = "Invalid request. " + "; ".join(parts)
    safe = [{"loc": e.get("loc"), "msg": e.get("msg"), "type": e.get("type")} for e in errors]
    return JSONResponse({"detail": detail, "errors": safe}, status_code=422)


@app.get("/health")
async def health(request: Request) -> dict:
    extractor: BillExtractor = request.app.state.extractor
    settings = request.app.state.settings
    return {
        "status": "ok",
        "version": __version__,
        "backend": extractor.backend.name,
        "model": extractor.backend.model,
        "limits": {
            "max_upload_mb": settings.max_upload_mb,
            "max_pages": settings.max_pages,
            "extractions_per_minute": settings.rate_limit_per_minute or None,
            "extractions_per_day": settings.rate_limit_per_day or None,
        },
        "formats": ["pdf", "png", "jpeg", "webp", *(["heic"] if HEIC_SUPPORTED else [])],
        "auth_required": request.app.state.guard.keys.enabled,
    }


@app.get("/metrics", include_in_schema=False)
async def metrics_endpoint(request: Request) -> Response:
    """Prometheus metrics. Protected by BILLX_METRICS_TOKEN, or else by the API keys."""
    if not request.app.state.guard.may_read_metrics(request.headers):
        return JSONResponse(
            {"detail": "Metrics need the metrics token or an API key."},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    metrics: Metrics = request.app.state.metrics
    return Response(metrics.render(), media_type=metrics.content_type)


@app.post(
    EXTRACT_PATH,
    response_model=ExtractionResult,
    dependencies=API_KEY_SECURITY,
    responses={
        400: {"description": "Empty file"},
        401: {"description": "Missing or unknown API key (when the server requires one)"},
        413: {"description": "File too large, or too many pixels"},
        415: {"description": "Not a readable PDF, PNG, JPEG, WebP or HEIC file"},
        422: {"description": "Model output never matched the schema, or no file field"},
        502: {"description": "Model provider error"},
        429: {"description": "Too many extractions from this client; see Retry-After"},
        503: {
            "description": "Server busy, daily budget spent, or model provider busy; "
            "see Retry-After"
        },
        504: {"description": "Model provider timed out"},
    },
)
async def extract_bill(
    request: Request,
    response: Response,
    file: UploadFile = File(..., description="Bill as PDF, PNG, JPEG, WebP or HEIC"),
) -> ExtractionResult:
    settings = request.app.state.settings
    extractor: BillExtractor = request.app.state.extractor
    request_id = _request_id(request)
    response.headers["X-Request-ID"] = request_id
    headers = {"X-Request-ID": request_id}

    limit = int(settings.max_upload_mb * 1024 * 1024)
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(
            413, f"File is larger than {settings.max_upload_mb:g} MB.", headers=headers
        )
    if not data:
        raise HTTPException(400, "The uploaded file is empty.", headers=headers)

    guard: Guard = request.app.state.guard
    metrics: Metrics = request.app.state.metrics
    model = extractor.backend.model
    outcome = "error"  # anything unexpected (a 500)

    # Error logs carry the error class and our own message, never the bill's contents.
    try:
        async with guard.concurrency.slot():
            result = await extractor.extract(data, request_id=request_id)
    except ServerBusyError as exc:
        outcome = "overloaded"
        log.warning("request_id=%s refused: all extraction slots busy", request_id)
        raise HTTPException(
            503,
            "The server is busy with other bills. Try again in a few seconds.",
            headers={**headers, "Retry-After": "5"},
        ) from exc
    except UnsupportedFileError as exc:
        outcome = "rejected_file"
        log.info("request_id=%s rejected: %s", request_id, exc)
        raise HTTPException(415, str(exc), headers=headers) from exc
    except ImageTooLargeError as exc:
        outcome = "rejected_file"
        log.info("request_id=%s rejected: %s", request_id, exc)
        raise HTTPException(413, str(exc), headers=headers) from exc
    except ExtractionError as exc:
        outcome = "schema_error"
        # The failed attempts were billed too.
        _account(guard, metrics, model, exc.input_tokens, exc.output_tokens)
        log.warning("request_id=%s extraction failed: %s", request_id, exc)
        raise HTTPException(
            422,
            "The model's answer did not match the bill schema, even after a repair attempt. "
            "Try a clearer photo or the PDF.",
            headers=headers,
        ) from exc
    except BackendTimeoutError as exc:
        outcome = "timeout"
        log.error("request_id=%s provider timeout: %s", request_id, exc)
        raise HTTPException(
            504, "The model took too long to answer. Try again.", headers=headers
        ) from exc
    except BackendRateLimitError as exc:
        outcome = "provider_busy"
        log.error("request_id=%s provider busy: %s", request_id, exc)
        raise HTTPException(
            503,
            "The model provider is busy. Try again in a minute.",
            headers={**headers, "Retry-After": "30"},
        ) from exc
    except BackendError as exc:
        outcome = "provider_error"
        log.error("request_id=%s backend error: %s", request_id, type(exc).__name__)
        log.debug("request_id=%s backend error detail: %s", request_id, exc)
        raise HTTPException(502, "The model provider returned an error.", headers=headers) from exc
    else:
        outcome = "needs_review" if result.needs_review else "ok"
    finally:
        metrics.extractions.labels(outcome).inc()

    meta = result.meta
    cost = _account(guard, metrics, model, meta.input_tokens or 0, meta.output_tokens or 0)
    metrics.extraction_duration.observe(meta.latency_ms / 1000)
    if meta.attempts > 1:
        metrics.repair_attempts.inc(meta.attempts - 1)
    failed_checks = [c.name for c in result.checks if c.status == "fail"]
    for name in failed_checks:
        metrics.check_failures.labels(name).inc()

    # One structured line per request. No bill contents are logged: bills are personal data.
    log.info(
        json.dumps(
            {
                "event": "bill_extracted",
                "request_id": request_id,
                "client": getattr(request.state, "client", None),
                "backend": meta.backend,
                "model": meta.model,
                "latency_ms": meta.latency_ms,
                "attempts": meta.attempts,
                "cost_usd": round(cost, 6) if cost is not None else None,
                "needs_review": result.needs_review,
                "failed_checks": failed_checks,
            }
        )
    )
    return result


def _account(
    guard: Guard, metrics: Metrics, model: str, input_tokens: int, output_tokens: int
) -> float | None:
    """Add a model call's tokens and estimated cost to the metrics and the daily budget."""
    cost = estimate_cost(model, input_tokens, output_tokens)
    metrics.record_tokens(input_tokens, output_tokens, cost)
    if cost:
        guard.budget.add(cost)
    return cost


@app.post(
    "/v1/savings",
    response_model=SavingsEstimate,
    dependencies=API_KEY_SECURITY,
    responses={
        401: {"description": "Missing or unknown API key (when the server requires one)"},
        422: {"description": "Saving cannot be estimated from this bill/target pair"},
    },
)
async def savings(request_body: SavingsRequest) -> SavingsEstimate:
    """Compare an extracted bill with a target tariff and estimate the annual saving.

    Takes the extraction (and optionally its derived figures) from
    POST /v1/bills/extract plus a target tariff. Costs exclude tax; see
    bill_extractor.savings for the assumptions.
    """
    try:
        return estimate_savings(
            request_body.extraction,
            request_body.target,
            derived=request_body.derived,
            needs_review=request_body.needs_review,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")
