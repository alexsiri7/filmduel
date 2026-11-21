"""FilmDuel — FastAPI application entry point."""

from __future__ import annotations

import logging
import logging.config
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import sentry_sdk
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from backend.config import (
    api_docs_enabled,
    detected_proxy_platform,
    get_settings,
    is_cleartext_public_redis_uri,
)
from backend.middleware.access_log_client import AccessLogClientMiddleware
from backend.middleware.body_limit import BodyLimitMiddleware
from backend.observability import LOGGING_CONFIG, SENTRY_OPTIONS
from backend.rate_limit import HEALTH_PATH, limiter
from backend.scheduler import build_scheduler
from backend.services.duel_rejections import record_duel_rejection
from backend.services.llm import LLMBusyError, LLMNotConfiguredError
from backend.services.quota import QuotaExceeded
from backend.services.tmdb import is_read_access_token
from backend.utils.provenance import is_spa_request
from backend.routers import (
    auth,
    movies,
    duels,
    rankings,
    suggestions,
    swipe,
    tournaments,
    feedback,
    users,
    csp_report,
)
from backend.schemas import SELF_DUEL_ERROR_MSG

logging.config.dictConfig(LOGGING_CONFIG)
logger = logging.getLogger(__name__)

settings = get_settings()

if settings.SENTRY_DSN:
    sentry_sdk.init(dsn=settings.SENTRY_DSN, **SENTRY_OPTIONS)

_docs_enabled = api_docs_enabled(settings.BASE_URL)

_scheduler = build_scheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    _scheduler.start()
    logger.info("retention_scheduler started")
    # Warn operators who deploy to hosted platforms without shared rate-limit
    # storage. (Missing SECURE_COOKIES on those platforms is rejected by Settings.)
    detected = detected_proxy_platform()
    if settings.RATE_LIMIT_STORAGE_URI:
        logger.info("rate_limit_storage: redis (shared, survives restarts)")
        if is_cleartext_public_redis_uri(settings.RATE_LIMIT_STORAGE_URI):
            logger.warning(
                "rate_limit_storage_cleartext: RATE_LIMIT_STORAGE_URI uses redis:// (no TLS) "
                "to a host that is not loopback, a private IP or an internal hostname, so "
                "rate-limit keys (client IPs, user IDs) cross the network in plaintext. Use "
                "rediss:// or a private-network address (on Railway, ${{Redis.REDIS_URL}}, "
                "not REDIS_PUBLIC_URL) (SEC-26, #798)."
            )
    elif detected:
        logger.warning(
            "rate_limit_storage_unset: detected platform env var %r but "
            "RATE_LIMIT_STORAGE_URI is not set. Rate-limit counters are per-process: "
            "they reset on every deploy and are not shared across replicas. "
            "Set RATE_LIMIT_STORAGE_URI to a redis:// URI to fix this.",
            detected,
        )
    if settings.TMDB_API_KEY and not is_read_access_token(settings.TMDB_API_KEY):
        logger.warning(
            "tmdb_v3_api_key: TMDB_API_KEY is not a v4 API Read Access Token, so it is "
            "sent to TMDB as an api_key URL query parameter and can leak via proxy logs "
            "and error reports. Replace it with the API Read Access Token from "
            "https://www.themoviedb.org/settings/api to authenticate via the "
            "Authorization header (SEC-019, #580)."
        )
    yield
    _scheduler.shutdown(wait=False)
    logger.info("retention_scheduler stopped")


app = FastAPI(
    title="FilmDuel",
    version="0.1.0",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
    lifespan=lifespan,
)


def _scrub_validation_errors(errors: list[dict]) -> list[dict]:
    """Strip 'input' values from Pydantic v2 error dicts before logging.

    Pydantic v2 includes the raw user-submitted value under the 'input' key.
    Removing it prevents free-text user data from appearing in logs/Sentry.
    The full errors() list (including 'input') is still returned to the client.

    Note: scrubbing is shallow (top-level 'input' only). Pydantic v2 flattens
    most errors, so nested inputs are rare. Revisit if discriminated unions are added.
    """
    return [{k: v for k, v in e.items() if k != "input"} for e in errors]


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    if any(SELF_DUEL_ERROR_MSG in e.get("msg", "") for e in exc.errors()):
        return JSONResponse(
            status_code=400,
            content={"detail": "A movie cannot duel against itself"},
        )
    if any(e.get("loc", ())[-1:] == ("pair_token",) for e in exc.errors()):
        record_duel_rejection("missing_pair_token", request.state.user_id)
        return JSONResponse(
            status_code=400,
            content={"detail": "Invalid pair token"},
        )
    logger.warning(
        "validation_error path=%s errors=%s",
        request.url.path,
        _scrub_validation_errors(exc.errors()),
    )
    return JSONResponse(
        status_code=422, content={"detail": _scrub_validation_errors(exc.errors())}
    )


@app.exception_handler(QuotaExceeded)
async def quota_exceeded_handler(request: Request, exc: QuotaExceeded):
    return JSONResponse(status_code=429, content={"detail": exc.quota.message})


@app.exception_handler(LLMBusyError)
async def llm_busy_handler(request: Request, exc: LLMBusyError):
    sentry_sdk.capture_exception(exc)
    return JSONResponse(
        status_code=503,
        content={"detail": "AI features are busy. Please try again in a moment."},
        headers={"Retry-After": "15"},
    )


@app.exception_handler(LLMNotConfiguredError)
async def llm_not_configured_handler(request: Request, exc: LLMNotConfiguredError):
    logger.warning("AI features unavailable (LLM_API_KEY not configured) path=%s", request.url.path)
    sentry_sdk.capture_exception(exc)
    return JSONResponse(status_code=503, content={"detail": "AI features are not available"})


# Rate limiting
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Request-body ceiling (SEC-03). Must be the innermost middleware (added
# first, so it ends up closest to the router) — csrf_origin_check and
# add_security_headers are BaseHTTPMiddleware-based and wrap any downstream
# receive() in an anyio TaskGroup; an HTTPException raised from inside that
# wrapped receive surfaces as an ExceptionGroup instead of a clean 413. With
# no BaseHTTPMiddleware between this and the router, FastAPI's body-read
# re-raises the HTTPException unchanged.
app.add_middleware(BodyLimitMiddleware)

# CORS — origins configurable via CORS_ORIGINS env var
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    # X-Requested-With is required for the CSRF bypass (see csrf_origin_check middleware)
    allow_headers=["Content-Type", "X-Requested-With"],
)


@app.middleware("http")
async def csrf_origin_check(request: Request, call_next):
    """Block state-changing requests from unexpected origins.

    Requests with X-Requested-With: XMLHttpRequest (set by our SPA) are
    accepted; anything else must carry an Origin (or Referer fallback) in the
    CORS allowlist. Requests with none of these headers are rejected.
    Exempt: GET, HEAD, OPTIONS (safe methods / preflight) and the CSP report
    endpoint.
    """
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return await call_next(request)

    # Browsers send CSP reports without X-Requested-With; the endpoint is
    # unauthenticated and changes no state, so there is nothing to forge.
    if request.url.path == csp_report.CSP_REPORT_PATH:
        return await call_next(request)

    if is_spa_request(request):
        return await call_next(request)

    origin = request.headers.get("origin") or request.headers.get("referer", "")

    # The SPA always sends X-Requested-With and browsers always send Origin on
    # cross-site POSTs, so a request with none of the three headers has no
    # provenance we can verify — reject rather than trust it.
    if not origin:
        logger.warning(
            "csrf_no_origin_rejected method=%s path=%s",
            request.method,
            request.url.path,
        )
        return JSONResponse(
            status_code=403,
            content={"detail": "CSRF check failed: missing Origin/Referer"},
        )

    # Normalise to scheme+host — strips path/query from Referer; Origin already
    # carries only scheme+host, so this is a no-op for them.
    parsed = urlparse(origin)
    origin_base = f"{parsed.scheme}://{parsed.netloc}"

    if origin_base in settings.CORS_ORIGINS:
        return await call_next(request)

    logger.warning(
        "csrf_check_failed method=%s origin=%r path=%s",
        request.method,
        origin_base,
        request.url.path,
    )
    return JSONResponse(
        status_code=403,
        content={"detail": "CSRF check failed: unexpected origin"},
    )


# API and auth responses carry personal data; static assets and the SPA shell stay cacheable.
_NO_STORE_PREFIXES = ("/api/", "/auth/")


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if settings.cookie_secure:
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains; preload"
        )
    route_csp = response.headers.get("Content-Security-Policy")
    connect_src = " ".join(filter(None, ["'self'", settings.frontend_sentry_origin]))
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "img-src 'self' https://image.tmdb.org data:; "
        "script-src 'self'; "
        "style-src 'self'; "
        f"connect-src {connect_src}; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "object-src 'none'; "
        f"report-uri {csp_report.CSP_REPORT_PATH}; "
        "report-to csp-endpoint"
    )
    if route_csp:
        # Browsers enforce each CSP header separately, so a route's own policy can only tighten.
        response.headers.append("Content-Security-Policy", route_csp)
    response.headers["Reporting-Endpoints"] = f'csp-endpoint="{csp_report.CSP_REPORT_PATH}"'
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    if request.url.path.startswith(_NO_STORE_PREFIXES):
        response.headers["Cache-Control"] = "no-store"
    return response


# Must stay the last middleware added, so it is outermost: a ContextVar set
# inside a BaseHTTPMiddleware is not visible where uvicorn writes the access log.
app.add_middleware(AccessLogClientMiddleware)


# Register API routers
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(movies.router)
app.include_router(duels.router)
app.include_router(rankings.router)
app.include_router(suggestions.router)
app.include_router(swipe.router)
app.include_router(tournaments.router)
app.include_router(feedback.router)
app.include_router(csp_report.router)


@app.get(HEALTH_PATH)
@limiter.limit("1000/minute")
async def health(request: Request):
    return {"status": "ok"}


# --- Static files / SPA fallback ---

STATIC_DIR = (Path(__file__).parent.parent / "frontend" / "dist").resolve()

if (STATIC_DIR / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")


@app.get("/{full_path:path}")
async def spa_fallback(full_path: str):
    """Serve the SPA index.html for any non-API route."""
    if not STATIC_DIR.is_dir():
        logger.warning("frontend/dist not found at %s — returning 503", STATIC_DIR)
        return JSONResponse({"detail": "Frontend not available"}, status_code=503)
    index_html = STATIC_DIR / "index.html"
    if not index_html.is_file():
        logger.error(
            "frontend/dist/index.html missing at %s — returning 503", index_html
        )
        return JSONResponse({"detail": "Frontend not available"}, status_code=503)
    file_path = (STATIC_DIR / full_path).resolve()
    if file_path.is_file():
        if file_path.is_relative_to(STATIC_DIR):
            return FileResponse(file_path)
        safe_path = full_path.replace("\n", "\\n").replace("\r", "\\r")
        logger.warning(
            "spa_fallback blocked out-of-bounds access: requested=%s", safe_path
        )
    return FileResponse(index_html)
