"""The FastAPI app. ``create_app`` wires settings, database, keys and routes together."""

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from partner_api_kit import db, idempotency, mapping, pagination, service
from partner_api_kit.clock import Clock, SystemClock
from partner_api_kit.config import Settings
from partner_api_kit.errors import ApiError
from partner_api_kit.ids import IdFactory
from partner_api_kit.keys import KeyStore, KeyStoreUnavailable, Principal
from partner_api_kit.public.v1 import (
    ErrorResponse,
    Page,
    SiteV1,
    StatusUpdateRequestV1,
    StatusUpdateV1,
    WorkOrderV1,
)
from partner_api_kit.ratelimit import RateLimiter

log = logging.getLogger("partner_api_kit")

API_TITLE = "Field Service Partner API"
API_VERSION = "1.1.0"


class WorkOrderPageV1(Page[WorkOrderV1]):
    pass


@dataclass
class AppContext:
    settings: Settings
    clock: Clock
    ids: IdFactory
    request_ids: IdFactory
    problems: list[str]
    engine: Engine | None
    sessions: sessionmaker | None
    keys: KeyStore | None
    limiter: RateLimiter


def build_context(
    settings: Settings,
    *,
    engine: Engine | None = None,
    clock: Clock | None = None,
    ids: IdFactory | None = None,
    request_ids: IdFactory | None = None,
) -> AppContext:
    clock = clock or SystemClock()
    ids = ids or IdFactory()
    problems = settings.problems()
    sessions = keys = None
    if engine is None and not problems:
        engine = db.make_engine(settings.effective_database_url())
    if engine is not None:
        sessions = db.make_session_factory(engine)
        pepper = settings.effective_pepper()
        if pepper is not None and not problems:
            keys = KeyStore(sessions, pepper, clock, ids)
    if problems:
        log.error("partner API refusing requests: %s", "; ".join(problems))
    return AppContext(
        settings=settings,
        clock=clock,
        ids=ids,
        request_ids=request_ids or IdFactory(),
        problems=problems,
        engine=engine,
        sessions=sessions,
        keys=keys,
        limiter=RateLimiter(clock),
    )


def _ctx(request: Request) -> AppContext:
    return request.app.state.ctx


def _error_json(request: Request, code: str, message: str, status: int, headers=None):
    body = {
        "error": {
            "code": code,
            "message": message,
            "request_id": getattr(request.state, "request_id", ""),
        }
    }
    return JSONResponse(body, status_code=status, headers=headers)


def require(scope: str):
    """Dependency: authenticate the key, apply its rate limit, check one scope."""

    def dependency(request: Request) -> Principal:
        ctx = _ctx(request)
        if ctx.problems or ctx.keys is None:
            raise ApiError("service_misconfigured")
        header = request.headers.get("authorization")
        if not header:
            raise ApiError("missing_api_key", headers={"WWW-Authenticate": "Bearer"})
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise ApiError("invalid_api_key", headers={"WWW-Authenticate": "Bearer"})
        try:
            principal = ctx.keys.verify(token.strip())
        except KeyStoreUnavailable as exc:
            log.error("key store unavailable: %s", exc)
            raise ApiError("key_store_unavailable") from exc
        if principal is None:
            raise ApiError("invalid_api_key", headers={"WWW-Authenticate": "Bearer"})
        decision = ctx.limiter.take(principal.key_id, principal.rate_limit_per_minute)
        request.state.rate = decision
        if not decision.allowed:
            raise ApiError(
                "rate_limited",
                f"Limit is {decision.limit} requests per minute for this key.",
                headers={"Retry-After": str(decision.retry_after)},
            )
        if scope not in principal.scopes:
            raise ApiError("insufficient_scope", f"This endpoint needs the {scope} scope.")
        request.state.principal = principal
        return principal

    dependency.__name__ = f"require_{scope.replace(':', '_')}"
    return dependency


def _install_openapi(app: FastAPI) -> None:
    """Drop FastAPI's default 422 schema: this API reports its own error shape."""
    original = app.openapi

    def openapi() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        spec = original()
        for item in spec.get("paths", {}).values():
            for operation in item.values():
                response = operation.get("responses", {}).get("422")
                ref = str(response.get("content", {})) if response else ""
                if "HTTPValidationError" in ref:
                    del operation["responses"]["422"]
        schemas = spec.get("components", {}).get("schemas", {})
        schemas.pop("HTTPValidationError", None)
        schemas.pop("ValidationError", None)
        app.openapi_schema = spec
        return spec

    app.openapi = openapi


def _responses(*codes: int) -> dict:
    return {code: {"model": ErrorResponse} for code in (401, 403, 429, 503, *codes)}


def create_app(
    settings: Settings | None = None,
    *,
    engine: Engine | None = None,
    clock: Clock | None = None,
    ids: IdFactory | None = None,
    request_ids: IdFactory | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    ctx = build_context(settings, engine=engine, clock=clock, ids=ids, request_ids=request_ids)
    app = FastAPI(
        title=API_TITLE,
        version=API_VERSION,
        description="Work orders and sites for scheduling partners. See the handoff doc.",
        generate_unique_id_function=lambda route: route.name,
    )
    app.state.ctx = ctx
    _install_openapi(app)

    @app.middleware("http")
    async def request_id_and_rate_headers(request: Request, call_next):
        request.state.request_id = ctx.request_ids.new("req", 12)
        response = await call_next(request)
        response.headers["Request-Id"] = request.state.request_id
        decision = getattr(request.state, "rate", None)
        if decision is not None:
            response.headers["RateLimit-Limit"] = str(decision.limit)
            response.headers["RateLimit-Remaining"] = str(decision.remaining)
        return response

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        return _error_json(request, exc.code, exc.message, exc.status, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        errors = exc.errors()
        first = errors[0] if errors else {"loc": (), "msg": "invalid request"}
        loc = [str(p) for p in first.get("loc", ())]
        if loc[:2] == ["header", "Idempotency-Key"]:
            spec = ApiError("idempotency_key_required")
            return _error_json(request, spec.code, spec.message, spec.status)
        where = ".".join(loc[1:]) or "request"
        message = f"{where}: {first.get('msg', 'invalid')}"
        if loc and loc[0] == "body":
            return _error_json(request, "validation_failed", message, 422)
        return _error_json(request, "invalid_parameter", message, 400)

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception):
        log.exception("unhandled error", exc_info=exc)
        return _error_json(request, "internal_error", "Unexpected server error.", 500)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        problems = list(ctx.problems)
        if not problems and ctx.sessions is not None:
            try:
                with ctx.sessions() as session:
                    session.execute(text("SELECT 1 FROM api_keys LIMIT 1"))
            except SQLAlchemyError:
                problems.append("key store is not reachable")
        if problems:
            return JSONResponse({"status": "unavailable", "problems": problems}, status_code=503)
        return {"status": "ok"}

    read_wo = Depends(require("read:work_orders"))

    @app.get(
        "/v1/work_orders",
        response_model=WorkOrderPageV1,
        responses=_responses(400),
        summary="List work orders, oldest change first",
        tags=["work orders"],
    )
    def list_work_orders(
        _: Annotated[Principal, read_wo],
        updated_since: Annotated[
            str | None,
            Query(
                description="Start of an incremental sync, inclusive. ISO 8601 with a zone.",
                json_schema_extra={"format": "date-time"},
            ),
        ] = None,
        cursor: Annotated[
            str | None, Query(description="`next_cursor` from a previous response.")
        ] = None,
        limit: Annotated[int, Query(ge=1, le=200, description="Page size.")] = 50,
    ) -> WorkOrderPageV1:
        if cursor and updated_since:
            raise ApiError("invalid_parameter", "Send either cursor or updated_since, not both.")
        if cursor:
            after = pagination.decode_cursor(cursor)
        elif updated_since:
            after = (pagination.parse_updated_since(updated_since), "")
        else:
            after = (pagination.parse_updated_since("1970-01-01T00:00:00Z"), "")
        with ctx.sessions() as session:
            rows, has_more, next_cursor = pagination.page_work_orders(session, after, limit)
            data = [mapping.work_order(r) for r in rows]
        return WorkOrderPageV1(data=data, has_more=has_more, next_cursor=next_cursor)

    @app.get(
        "/v1/work_orders/{work_order_id}",
        response_model=WorkOrderV1,
        responses=_responses(404),
        summary="Fetch one work order",
        tags=["work orders"],
    )
    def get_work_order(
        _: Annotated[Principal, read_wo],
        work_order_id: Annotated[str, Path(description="Public id, e.g. wo_...")],
    ) -> WorkOrderV1:
        with ctx.sessions() as session:
            row = session.scalars(
                select(db.WorkOrder).where(db.WorkOrder.public_id == work_order_id)
            ).first()
            if row is None:
                raise ApiError("not_found", f"No work order {work_order_id}.")
            return mapping.work_order(row)

    @app.get(
        "/v1/sites/{site_id}",
        response_model=SiteV1,
        responses=_responses(404),
        summary="Fetch one site",
        tags=["sites"],
    )
    def get_site(
        _: Annotated[Principal, Depends(require("read:sites"))],
        site_id: Annotated[str, Path(description="Public id, e.g. site_...")],
    ) -> SiteV1:
        with ctx.sessions() as session:
            row = session.scalars(select(db.Site).where(db.Site.public_id == site_id)).first()
            if row is None:
                raise ApiError("not_found", f"No site {site_id}.")
            return mapping.site(row)

    @app.post(
        "/v1/work_orders/{work_order_id}/status_updates",
        response_model=StatusUpdateV1,
        status_code=201,
        responses=_responses(400, 404, 409, 422),
        summary="Report a status change from the field",
        tags=["work orders"],
    )
    def post_status_update(
        request: Request,
        principal: Annotated[Principal, Depends(require("write:status"))],
        work_order_id: Annotated[str, Path(description="Public id, e.g. wo_...")],
        body: StatusUpdateRequestV1,
        idempotency_key: Annotated[
            str,
            Header(
                alias="Idempotency-Key",
                min_length=1,
                max_length=255,
                description="Unique per action. Retries of the same action reuse it.",
            ),
        ],
    ):
        fingerprint = idempotency.request_hash(
            "POST", request.url.path, body.model_dump(mode="json")
        )

        def action(session):
            result = service.record_status_update(
                session, ctx.clock, ctx.ids, principal.consumer, work_order_id, body
            )
            return 201, result.model_dump(mode="json")

        stored = idempotency.run(
            ctx.sessions,
            principal.consumer,
            idempotency_key,
            fingerprint,
            ctx.clock.now(),
            action,
            ttl=timedelta(hours=ctx.settings.idempotency_ttl_hours),
        )
        headers = {"Idempotent-Replayed": "true"} if stored.replayed else None
        return JSONResponse(stored.body, status_code=stored.status, headers=headers)

    return app
