"""Shared plugin response handling for public ingress and local workers."""

import json
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from typing import Any

import pytz
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette import status
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from framex.config import Engine, settings
from framex.consts import API_PRE_STR, DOCS_URL, OPENAPI_URL, PROJECT_NAME, PROXY_PLUGIN_NAME, VERSION
from framex.driver.errors import format_plugin_error
from framex.plugin.resolver import reset_current_remote_apis, set_current_remote_apis
from framex.utils import StreamEnventType, make_stream_event, safe_error_message


def _is_stream_route(request: Request) -> bool:
    route = request.scope.get("route")
    response_class = getattr(route, "response_class", None)
    return isinstance(response_class, type) and issubclass(response_class, StreamingResponse)


def _stream_error_response(
    status_code: int,
    message: Any,
    *,
    code: str | None = None,
    detail: Any | None = None,
    headers: dict[str, str] | None = None,
) -> StreamingResponse:
    data = {"status": status_code, "message": message}
    if code is not None:
        data["code"] = code
    if detail is not None:
        data["detail"] = detail
    return StreamingResponse(
        iter([make_stream_event(StreamEnventType.ERROR, data)]),
        media_type="text/event-stream",
        status_code=status_code,
        headers=headers,
    )


def create_ingress_app() -> FastAPI:
    """Create the common plugin application without public server routes."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        supervisor = getattr(app.state, "plugin_supervisor", None)
        async with AsyncExitStack() as stack:
            if supervisor is not None:
                await stack.enter_async_context(supervisor.run())
            elif settings.server.engine is Engine.SINGLE:
                deployments = app.state.deployments_dict
                if proxy := deployments.get(PROXY_PLUGIN_NAME):
                    await stack.enter_async_context(proxy.client)
                for deployment in deployments.values():
                    token = set_current_remote_apis(deployment.remote_apis)
                    try:
                        await deployment.on_start()
                    finally:
                        reset_current_remote_apis(token)
                for info in app.state.plugin_info_map.values():
                    info.status = "FAILED" if info.load_error else "READY"
            yield

    application = FastAPI(
        title=PROJECT_NAME,
        debug=False,
        version=VERSION,
        openapi_url=None,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        redirect_slashes=False,
    )

    application.state.deployments_dict = {}
    application.state.tags_metadata_map = []
    application.state.plugin_info_map = {}

    @application.exception_handler(RequestValidationError)
    async def _request_validation_exception_handler(request, exc):  # noqa
        if _is_stream_route(request):
            return _stream_error_response(
                422,
                "Request validation failed",
                detail=jsonable_encoder(exc.errors()),
            )
        return await request_validation_exception_handler(request, exc)

    @application.exception_handler(HTTPException)
    async def _http_exception_handler(request, exc):  # noqa
        headers = getattr(exc, "headers", None)
        if _is_stream_route(request):
            return _stream_error_response(exc.status_code, exc.detail, headers=headers)
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "status": exc.status_code,
                "message": exc.detail,
                "is_middleware_error": True,
            },
            headers=headers,
        )

    @application.exception_handler(Exception)
    async def _general_exception_handler(request, exc):  # noqa
        if getattr(request.state, "normalize_plugin_errors", False):
            error: dict[str, Any] = dict(format_plugin_error(exc))
        else:
            error = {"status": status.HTTP_500_INTERNAL_SERVER_ERROR, "message": safe_error_message(exc)}
        if _is_stream_route(request):
            return _stream_error_response(error["status"], error["message"], code=error.get("code"))
        error["timestamp"] = pytz.timezone("Asia/Shanghai").localize(datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
        return JSONResponse(
            status_code=error["status"],
            content=error,
        )

    application.add_middleware(_ResponseMiddleware)
    return application


class _ResponseMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or not scope["path"].startswith(API_PRE_STR)
            or scope["path"] in (DOCS_URL, OPENAPI_URL, *settings.server.excluded_log_paths)
        ):
            await self.app(scope, receive, send)
            return

        start: Message | None = None

        async def wrap(message: Message) -> None:
            nonlocal start
            if message["type"] == "http.response.start" and not scope.get("state", {}).get("forwarded_response"):
                headers = Headers(scope=message)
                if headers.get("x-raw-output") != "True" and not headers.get("content-type", "").startswith(
                    "text/event-stream"
                ):
                    start = message
                    return
            if start is None or message["type"] != "http.response.body":
                await send(message)
                return
            # FastAPI emits JSON in one message. Pass streams through without buffering.
            if message.get("more_body"):
                await send(start)
                start = None
                await send(message)
                return

            body = json.loads(message["body"])
            status_code = start["status"]
            content: dict[str, Any] = {
                "timestamp": pytz.timezone("Asia/Shanghai").localize(datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
            }
            if isinstance(body, dict) and body.get("is_middleware_error", False):
                missing = (
                    status_code == 404
                    and getattr(scope["app"].state, "plugin_supervisor", None) is not None
                    and "route" not in scope
                )
                status_code = 404 if missing else 200
                content.update(status=body["status"], message=body["message"])
            else:
                content.update(
                    status=status_code, message="success" if status_code == 200 else "unexpected code", data=body
                )
            response = JSONResponse(content, status_code=status_code)
            response.raw_headers.extend(
                (k, v) for k, v in start["headers"] if k not in {b"content-length", b"content-type"}
            )
            await response(scope, receive, send)

        await self.app(scope, receive, wrap)
