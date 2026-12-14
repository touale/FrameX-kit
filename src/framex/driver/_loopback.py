"""Private HTTP transport for the local plugin supervisor and its workers."""

import asyncio
import hmac
import socket
import ssl
import time
from collections.abc import AsyncGenerator, Generator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy
from itertools import cycle
from typing import Any

import httpx
import uvicorn
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field
from starlette.types import ASGIApp

KEY_HEADER = "x-framex-worker-key"
PEER_HEADER = "x-framex-peer"
INTERNAL_HEADER = "x-framex-worker-internal"
ROUTE_HEADER = "x-framex-worker-route"


def loopback_client(*, max_connections: int = 100) -> httpx.AsyncClient:
    # A pool serves unrelated requests, so it must never retain session state.
    return httpx.AsyncClient(
        trust_env=False,
        # The private endpoints only use HTTP. Avoid loading the CA bundle in every pool.
        verify=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
        timeout=600,
        limits=httpx.Limits(max_connections=max_connections, max_keepalive_connections=20),
        cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
    )


async def forward_clients(stack: AsyncExitStack) -> Iterator[httpx.AsyncClient]:
    # HTTPX scans each pool on checkout and release. Limit scan size and keep
    # these 100 connections separate from control traffic.
    return cycle([await stack.enter_async_context(loopback_client(max_connections=25)) for _ in range(4)])


class RouteInfo(BaseModel):
    path: str
    methods: list[str]
    stream: bool
    auth_keys: list[str] | None


class Manifest(BaseModel):
    routes: list[RouteInfo]
    required: list[str]
    metadata_name: str | None
    version: str | None
    repo_url: str | None


class StartupResult(BaseModel):
    port: int = Field(gt=0, le=65535)
    openapi: dict[str, Any]
    routes: list[RouteInfo]


class Peer(BaseModel):
    url: str
    target: str
    expires: int
    token: str = Field(repr=False)


def peer_token(key: str, caller: str, expires: int, path: str) -> str:
    # Each worker has a unique key for this process lifetime.
    scope = f"{caller}.{expires}"
    signature = hmac.digest(key.encode(), f"invoke:{scope}:{path}".encode(), "sha256")
    return f"{scope}.{signature.hex()}"


def authorized_peer(token: str, key: str, path: str, revoked: set[str]) -> bool:
    caller, _, rest = token.partition(".")
    expiry, _, _ = rest.partition(".")
    if caller in revoked or not expiry.isdecimal() or len(expiry) > 20 or int(expiry) <= time.monotonic():
        return False
    return hmac.compare_digest(token.encode(), peer_token(key, caller, int(expiry), path).encode())


class _PrivateServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        # The public server owns the process signal handlers.
        yield


@asynccontextmanager
async def serve_private(app: ASGIApp) -> AsyncGenerator[str, None]:
    config = uvicorn.Config(
        app,
        lifespan="off",
        ws="none",
        proxy_headers=False,
        access_log=False,
        log_config=None,
        timeout_keep_alive=10,
        timeout_graceful_shutdown=1,
    )
    server = _PrivateServer(config)
    with socket.socket() as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.bind(("127.0.0.1", 0))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Private server failed to start")
                await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


async def invoke(
    client: httpx.AsyncClient, url: str, key: str, path: str, kwargs: dict[str, Any], *, peer: bool = False
) -> Any:
    try:
        response = await client.post(
            f"{url}/invoke",
            headers={PEER_HEADER if peer else KEY_HEADER: key, INTERNAL_HEADER: "1"},
            json={"path": path, "kwargs": jsonable_encoder(kwargs)},
        )
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Plugin unavailable") from exc
    if response.is_error:
        raise HTTPException(response.status_code, "Plugin call failed")
    return response.json()
