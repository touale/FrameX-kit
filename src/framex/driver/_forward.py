"""Public routes and OpenAPI descriptions for isolated plugins."""

from collections.abc import AsyncIterator, Iterator
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
from anyio import CancelScope
from fastapi import HTTPException, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from framex.config import settings
from framex.consts import CACHE_REQUEST_HEADER
from framex.driver._loopback import KEY_HEADER, ROUTE_HEADER, RouteInfo
from framex.driver._responses import _stream_error_response
from framex.driver.ingress import verify_api_key
from framex.utils import StreamEnventType, make_stream_event

if TYPE_CHECKING:
    from framex.driver.isolation import _Worker


def merge_schema(schema: dict[str, Any], name: str, source: dict[str, Any]) -> None:
    # Distinct workers can both define a model with the same Python name.
    prefix = f"{name}__"

    def scoped(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: scoped(item) for key, item in value.items()}
        if isinstance(value, list):
            return [scoped(item) for item in value]
        if isinstance(value, str) and value.startswith("#/components/schemas/"):
            return value.replace("#/components/schemas/", f"#/components/schemas/{prefix}", 1)
        return value

    schema["paths"].update(scoped(source["paths"]))
    for section, items in source.get("components", {}).items():
        dest = schema.setdefault("components", {}).setdefault(section, {})
        for key, value in items.items():
            dest.setdefault(prefix + key if section == "schemas" else key, scoped(value))
    schema.setdefault("tags", []).extend(source.get("tags", []))


def forward_route(worker: "_Worker", spec: RouteInfo, clients: Iterator[httpx.AsyncClient]) -> Route:
    keys = spec.auth_keys if spec.auth_keys is not None else settings.auth.get_auth_keys(spec.path)

    def unavailable() -> Response:
        if spec.stream:
            return _stream_error_response(503, "Plugin unavailable")
        return JSONResponse({"status": 503, "message": "Plugin unavailable"}, status_code=503)

    async def forward(request: Request) -> ASGIApp:
        try:
            verify_api_key(request, spec.path, keys, request.headers.get("Authorization"))
        except HTTPException as exc:
            if spec.stream:
                return _stream_error_response(exc.status_code, exc.detail)
            raise
        request.state.forwarded_response = True
        if not worker.available:
            return unavailable()

        headers = {KEY_HEADER: worker.key, ROUTE_HEADER: quote(spec.path)}
        for header in ("content-type", "content-length", CACHE_REQUEST_HEADER):
            if header in request.headers:
                headers[header] = request.headers[header]
        raw_path = request.scope.get("raw_path") or request.url.path.encode()
        query = request.scope["query_string"]
        url = httpx.URL(worker.url).copy_with(raw_path=raw_path + (b"?" + query if query else b""))
        # Do not attach cookies collected by the shared HTTP client.
        empty = (
            request.method == "GET"
            and "transfer-encoding" not in request.headers
            and request.headers.get("content-length", "0") == "0"
        )
        upstream = httpx.Request(request.method, url, headers=headers, content=None if empty else request.stream())
        try:
            response = await next(clients).send(upstream, stream=spec.stream)
        except httpx.HTTPError:
            return unavailable()

        response_headers = {
            k: v
            for k, v in response.headers.items()
            if k not in {"connection", "transfer-encoding", "content-length", "content-encoding", "date", "server"}
        }
        if not spec.stream:
            return Response(response.content, status_code=response.status_code, headers=response_headers)

        async def chunks() -> AsyncIterator[bytes]:
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            except httpx.HTTPError:
                yield make_stream_event(
                    StreamEnventType.ERROR, {"status": 503, "message": "Plugin unavailable"}
                ).encode()

        async def stream(scope: Scope, receive: Receive, send: Send) -> None:
            try:
                await StreamingResponse(chunks(), status_code=response.status_code, headers=response_headers)(
                    scope, receive, send
                )
            finally:
                # Sending the headers can fail before iteration of chunks() starts.
                with CancelScope(shield=True):
                    await response.aclose()

        return stream

    return Route(spec.path, forward, methods=spec.methods)
