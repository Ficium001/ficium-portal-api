# =============================================================================
# ficium-portal-api — Application entrypoint
# =============================================================================

import asyncio
import re
from contextlib import asynccontextmanager

import structlog
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded

from . import maintenance
from .api.acceptance import router as acceptance_router
from .api.access_requests import router as access_requests_router
from .api.api_keys import router as api_keys_router
from .api.approval_engine import router as approval_engine_router
from .api.approvals import router as approvals_router
from .api.autobid import router as autobid_router
from .api.benefits import router as benefits_router
from .api.bids import router as bids_router
from .api.booking import router as booking_router
from .api.catalog import router as catalog_router
from .api.client_contact import router as client_contact_router
from .api.client_tiers import router as client_tiers_router
from .api.client_wait import router as client_wait_router
from .api.controls import router as controls_router
from .api.deal_document_uploads import router as deal_document_uploads_router
from .api.deal_documents import router as deal_documents_router
from .api.deal_report import router as deal_report_router
from .api.deal_tasks import router as deal_tasks_router
from .api.departments import router as departments_router
from .api.doc_templates.router import router as doc_templates_router
from .api.documents import router as documents_router
from .api.entitlements import router as entitlements_router
from .api.esign import router as esign_router
from .api.groups import router as groups_router
from .api.institutions import router as institutions_router
from .api.integration import router as integration_router
from .api.internal_admin import router as internal_admin_router
from .api.joint_requests import router as joint_requests_router
from .api.marketplace import router as marketplace_router
from .api.members import router as members_router
from .api.net_worth import router as net_worth_router
from .api.notifications import router as notifications_router
from .api.offer_flow import router as offer_flow_router
from .api.offer_setup import router as offer_setup_router
from .api.onboarding import router as onboarding_router
from .api.pipeline import router as pipeline_router
from .api.pipeline_templates import router as pipeline_templates_router
from .api.portal_badges import router as portal_badges_router
from .api.product_limits import router as product_limits_router
from .api.reference_rates import router as reference_rates_router
from .api.request_chat import router as request_chat_router
from .api.sections import router as sections_router
from .api.security_settings import router as security_settings_router
from .api.session import router as session_router
from .api.test_requests import router as test_requests_router
from .api.v1.docs import router as v1_docs_router
from .api.v1.marketplace import router as v1_marketplace_router
from .api.v1.unknown import router as v1_unknown_router
from .api.webhooks import router as webhooks_router
from .api.work_calendar import router as work_calendar_router
from .core import api_traffic, approval_outbox, call_log, cell, problems, sealed, webhooks
from .core.config import settings
from .core.db import close_pool, init_pool
from .core.health import CHECKS
from .core.observability import (
    RequestObservabilityMiddleware,
    configure_logging,
    describe_error,
    metrics_endpoint,
)
from .core.ratelimit import TooManyRequests, limiter, too_many_requests
from .core.response_headers import DefaultResponseHeadersMiddleware
from .integration import dispatcher as integration_dispatcher

configure_logging(env=settings.env, level=settings.log_level)
log = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("portal_api_starting", env=settings.env, model=settings.deployment_model)
    init_pool()
    await asyncio.to_thread(cell.claim_database)   # another bank's database: the API does not start
    stop = asyncio.Event()
    dispatcher: asyncio.Task[None] | None = None
    if settings.integration_outbound_enabled:
        dispatcher = asyncio.create_task(integration_dispatcher.run_forever(stop))
    traffic_task = asyncio.create_task(api_traffic.run_forever(stop))
    call_log_task = asyncio.create_task(call_log.run_forever(stop))
    if not sealed.ready():
        log.error("secrets_key_missing", reason="SECRETS_KEY is not set or not valid: webhooks and "
                  "decision engines cannot be added, and nothing signed is sent")
    maintenance_task: asyncio.Task[None] | None = None
    if settings.maintenance_close_expired_enabled:
        maintenance_task = asyncio.create_task(maintenance.run_forever(stop))
    outbox_task: asyncio.Task[None] | None = None
    if settings.approval_outbox_enabled:
        outbox_task = asyncio.create_task(approval_outbox.run_forever(stop))
    webhook_task: asyncio.Task[None] | None = None
    if settings.webhook_queue_enabled:
        webhook_task = asyncio.create_task(webhooks.run_forever(stop))
    # Origination stops at the bid without these: borrowers get 503 on accept, uploads are off.
    # Loud on every boot in production so a missing env var can't hide.
    if settings.env == "production":
        if not settings.integration_acceptance_enabled:
            log.warning("origination_blocked", reason="INTEGRATION_ACCEPTANCE_ENABLED is off: "
                        "no borrower can accept a bid")
        if not settings.integration_documents_enabled:
            log.warning("origination_degraded", reason="INTEGRATION_DOCUMENTS_ENABLED is off: "
                        "borrowers cannot upload deal documents")
        if not settings.trust_cf_connecting_ip:
            log.warning("client_address_unknown", reason="TRUST_CF_CONNECTING_IP is off: signing "
                        "evidence and rate limits see the tunnel's address, not the caller's")
    log.info("portal_api_ready", integration_outbound=settings.integration_outbound_enabled,
             integration_acceptance=settings.integration_acceptance_enabled,
             integration_documents=settings.integration_documents_enabled,
             maintenance_close_expired=settings.maintenance_close_expired_enabled,
             approval_outbox=settings.approval_outbox_enabled,
             webhook_queue=settings.webhook_queue_enabled,
             integration_inbound=bool(settings.integration_inbound_keys))
    yield
    stop.set()
    if dispatcher is not None:
        await dispatcher
    if maintenance_task is not None:
        await maintenance_task
    if outbox_task is not None:
        await outbox_task
    if webhook_task is not None:
        await webhook_task
    await traffic_task
    await call_log_task
    close_pool()
    log.info("portal_api_stopped")


# The full reference names every route, the internal ones too: development only. Banks have
# theirs at /v1/docs (api/v1/docs.py).
_dev = settings.env == "development"
app = FastAPI(
    title="Ficium Portal API",
    version=settings.version,
    lifespan=lifespan,
    docs_url="/docs" if _dev else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _dev else None,
)

# Rate limits: core/ratelimit.py. One 429 answer for all of them.
app.state.limiter = limiter
problems.install(app)
app.add_exception_handler(RateLimitExceeded, too_many_requests)
app.add_exception_handler(TooManyRequests, too_many_requests)


_origins = [o.strip() for o in settings.allowed_origins.split(",") if o.strip()]
_origin_re = re.compile(settings.allowed_origin_regex) if settings.allowed_origin_regex else None


def _cors_headers(request: Request) -> dict[str, str]:
    """The CORS headers CORSMiddleware would have added for this request."""
    origin = request.headers.get("origin")
    if not origin:
        return {}
    if origin in _origins or (_origin_re is not None and _origin_re.fullmatch(origin)):
        return {"Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Credentials": "true", "Vary": "Origin"}
    return {}


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """
    Log an unhandled exception and return a generic 500 the browser can read.

    Starlette routes a handler for the base Exception (or status 500) to
    ServerErrorMiddleware, the OUTERMOST layer, outside CORSMiddleware. So the
    500 never passes back through CORS and the browser reports a CORS error,
    hiding the real failure. (The Aug 2026 version of this handler assumed it
    ran inside CORS; it didn't, and every 500 still showed as CORS: the
    doc-templates missing GRANT, then the workflow editor's broken SQL in
    Oct 2026.) The handler therefore adds the same CORS headers itself, from
    the same allow-list.
    """
    request_id = getattr(request.state, "request_id", None)
    log.error(
        "unhandled_exception",
        path=request.url.path,
        method=request.method,
        error=describe_error(exc),
        error_type=type(exc).__name__,
        **getattr(request.state, "log", {}),
    )
    # The id is in the body too: it is what a person copies into a support request.
    return problems.problem_response(
        request, 500, "internal_error",
        "Something went wrong on our side. Quote the request id to Ficium support.",
        _cors_headers(request) | ({"X-Request-Id": request_id} if request_id else {}))


app.add_middleware(DefaultResponseHeadersMiddleware)

app.add_middleware(api_traffic.ApiTrafficMiddleware)
app.add_middleware(RequestObservabilityMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_origin_regex=settings.allowed_origin_regex or None,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    expose_headers=["X-Request-Id", "Retry-After"],
)


@app.get("/health", tags=["health"])
async def health() -> dict:
    return {"status": "ok", "service": "ficium-portal-api", "version": settings.version}


def _works(what: str) -> JSONResponse:
    ok = CHECKS[what].ok()
    return JSONResponse({"status": "ok" if ok else "down"}, status_code=200 if ok else 503)


@app.get("/health/database", tags=["health"])
def health_database() -> JSONResponse:
    """200, or 503 when our database does not answer (core/health.py)."""
    return _works("database")


@app.get("/health/sign-in", tags=["health"])
def health_sign_in() -> JSONResponse:
    """200, or 503 when nobody can sign in (core/health.py)."""
    return _works("sign-in")


app.add_route("/metrics", metrics_endpoint, methods=["GET"], include_in_schema=False)
# The old single-actor platform admin (/admin/*) was removed on 2026-11-14: staff use the admin
# sites, which reach this API only through /internal/admin/v1 (signed, staff MFA, four-eyes).
app.include_router(institutions_router)
app.include_router(members_router)
app.include_router(session_router)      # resolved caller context (any login service)
app.include_router(approvals_router)
app.include_router(approval_engine_router)  # configurable chains (inst:approvals)
app.include_router(groups_router)
app.include_router(marketplace_router)
app.include_router(bids_router)
app.include_router(request_chat_router)  # per-lender request chat (proxies App DB)
app.include_router(entitlements_router)  # module packaging (plat:billing)
app.include_router(autobid_router)  # auto-bid rules engine (inst:autobid)
app.include_router(catalog_router)
app.include_router(benefits_router)
app.include_router(documents_router)
app.include_router(esign_router)        # e-signature envelopes + public ceremony
app.include_router(pipeline_templates_router)
app.include_router(deal_documents_router)   # document checklist (db/027)
app.include_router(doc_templates_router)  # document template designer (inst:doctemplates)
app.include_router(booking_router)        # deal booking hand-off (inst:booking)
app.include_router(pipeline_router)
app.include_router(deal_tasks_router)     # tasks given to a colleague by name (db/124)
app.include_router(deal_report_router)    # the proposal report: where a deal stands
app.include_router(notifications_router)
app.include_router(product_limits_router)
app.include_router(client_contact_router)  # how soon the bank contacts a client (db/117)
app.include_router(reference_rates_router)
app.include_router(sections_router)    # who inside the bank gets which request (db/141)
app.include_router(departments_router) # who inside the bank works on a deal (db/143)
app.include_router(joint_requests_router) # whose figures count on a joint request (db/148)
app.include_router(client_wait_router) # while a deal waits for the client (db/144)
app.include_router(work_calendar_router) # when the bank works (db/145)
app.include_router(net_worth_router)    # the bank's own net worth ranges (db/142)
app.include_router(client_tiers_router)    # the bank's own client tiers (db/140)
app.include_router(portal_badges_router)
app.include_router(api_keys_router)     # institution API key management
app.include_router(webhooks_router)     # webhook CRUD + delivery log
app.include_router(v1_marketplace_router)  # the bank API, /v1 (API keys)
app.include_router(v1_docs_router)         # its reference: /v1/docs, /v1/openapi.json
app.include_router(integration_router)     # contract v1 inbound events (signed, B2I)
app.include_router(acceptance_router)      # contract v1 acceptance call (own key, OFF by default)
app.include_router(deal_document_uploads_router)  # contract 1.5 borrower uploads (OFF by default)
app.include_router(controls_router)        # four-eyes switches (Setup > Controls)
app.include_router(test_requests_router)  # Setup > Test requests (TEST_REQUESTS only)
app.include_router(internal_admin_router)  # admin site channel: signed + staff MFA token, API only
# Institution applications (public, record only): never in a bank's own copy.
app.include_router(access_requests_router, dependencies=[Depends(cell.shared_only)])
app.include_router(v1_unknown_router)      # LAST: any other /v1 address
# Open self-registration (/auth/register, /auth/provision-member) was removed on 2026-11-14:
# institutions apply via /access-requests and are provisioned by two admins.
app.include_router(offer_flow_router)       # one-step send offer from a deal
app.include_router(offer_setup_router)      # offer setup checklist + standard defaults
app.include_router(security_settings_router)  # Setup > Security: bank sign-in rules (ADR 0009)
app.include_router(onboarding_router)      # onboarding submit (documents + prefs + stage)
