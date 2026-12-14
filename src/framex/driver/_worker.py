"""Run one plugin in a fresh interpreter, including its import and startup."""

import asyncio
import json
import secrets
import signal
import sys
import time
from collections.abc import Iterator
from contextlib import AsyncExitStack
from functools import partial
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute
from starlette.datastructures import MutableHeaders
from starlette.responses import Response, StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from framex.adapter import get_adapter
from framex.config import settings
from framex.consts import PROXY_FUNC_HTTP_PATH, PROXY_PLUGIN_NAME
from framex.driver._loopback import (
    INTERNAL_HEADER,
    KEY_HEADER,
    PEER_HEADER,
    ROUTE_HEADER,
    Manifest,
    Peer,
    RouteInfo,
    StartupResult,
    authorized_peer,
    forward_clients,
    invoke,
    loopback_client,
    serve_private,
)
from framex.driver._proxy import ProxyHandle
from framex.log import logger
from framex.plugin import _manager, call_plugin_api, get_http_plugin_apis, get_plugin
from framex.plugin.model import ApiType, Plugin, PluginApi
from framex.plugin.resolver import reset_current_remote_apis, set_current_remote_apis


def _manifest(plugin: Plugin, apis: list[PluginApi]) -> Manifest:
    meta = plugin.metadata
    return Manifest(
        routes=[
            RouteInfo(
                path=api.api, methods=api.methods, stream=api.stream, auth_keys=api.extend_kwargs.get("auth_keys")
            )
            for api in apis
            if api.api
        ],
        required=[name for name in plugin.required_remote_apis if _manager.get_api(name) is None],
        metadata_name=meta.name if meta else None,
        version=meta.version if meta else None,
        repo_url=meta.url if meta else None,
    )


class _Dependencies:
    def __init__(self, client: httpx.AsyncClient, url: str, key: str, clients: Iterator[httpx.AsyncClient]):
        self.clients = clients
        self.client = client
        self.url = url
        self.key = key
        self.revoked: set[str] = set()
        self.targets: dict[str, Peer] = {}

    async def call(self, path: str, /, **kwargs: Any) -> Any:
        peer = self.targets.get(path)
        if peer is None or peer.expires <= time.monotonic() + 1:
            try:
                response = await self.client.post(
                    f"{self.url}/resolve", headers={KEY_HEADER: self.key}, json={"path": path}
                )
            except httpx.HTTPError as exc:
                raise HTTPException(503, "Plugin unavailable") from exc
            if response.is_error:
                raise HTTPException(response.status_code, "Plugin call failed")
            resolved = response.json()
            if resolved is None:
                # Dynamic proxy mappings and registered callbacks belong to the supervisor.
                return await invoke(self.client, self.url, self.key, path, kwargs)
            peer = Peer.model_validate(resolved)
            if peer.target in self.revoked:
                raise HTTPException(503, "Plugin unavailable")
            self.targets[path] = peer
        try:
            return await invoke(next(self.clients), peer.url, peer.token, path, kwargs, peer=True)
        except HTTPException:
            # Only resolve on the next call. The target may have already executed this one.
            self.targets.pop(path, None)
            raise


def _gateway(app: FastAPI, apis: list[PluginApi], dependencies: _Dependencies, proxy: Any) -> ASGIApp:
    internal = FastAPI(openapi_url=None)
    paths = {api.api: api for api in apis}
    key = dependencies.key

    @internal.post("/revoke")
    async def revoke(payload: dict[str, str]) -> None:
        peer = payload["peer"]
        dependencies.revoked.add(peer)
        dependencies.targets = {k: v for k, v in dependencies.targets.items() if v.target != peer}

    @internal.post("/invoke")
    async def dispatch(request: Request, payload: dict[str, Any]) -> Any:
        path, kwargs = payload["path"], payload["kwargs"]
        if PEER_HEADER in request.headers and (
            not isinstance(path, str)
            or path == PROXY_FUNC_HTTP_PATH
            or path not in paths
            or not authorized_peer(request.headers[PEER_HEADER], key, path, dependencies.revoked)
        ):
            raise HTTPException(403)
        if path == PROXY_FUNC_HTTP_PATH and proxy is not None:
            if isinstance(proxy, ProxyHandle):
                return await proxy.invoke_registered(**kwargs)
            return await proxy.call_proxy_function(**kwargs)
        api = paths.get(path)
        if proxy is not None and not isinstance(proxy, ProxyHandle) and path in proxy.func_map:
            api = PluginApi(api=path, deployment_name=PROXY_PLUGIN_NAME, call_type=ApiType.PROXY)
            return await get_adapter().call_func(api, **kwargs)
        if api is None:
            raise HTTPException(404)
        return await call_plugin_api(api, **kwargs)

    @internal.get("/health")
    async def health() -> str:
        return "ok"

    async def gateway(scope: Scope, receive: Receive, send: Send) -> None:
        headers = MutableHeaders(scope=scope)
        if PEER_HEADER in headers and scope["path"] == "/invoke" and scope["method"] == "POST":
            await internal(scope, receive, send)
            return
        if not secrets.compare_digest(headers.get(KEY_HEADER, "").encode(), key.encode()):
            await Response(status_code=403)(scope, receive, send)
            return
        del headers[KEY_HEADER]
        if ROUTE_HEADER in headers:
            scope["framex.authorized_route"] = unquote(headers[ROUTE_HEADER])
            del headers[ROUTE_HEADER]
        target = internal if INTERNAL_HEADER in headers else app
        await target(scope, receive, send)

    return gateway


async def _start(module: str, url: str, key: str, client: httpx.AsyncClient, stack: AsyncExitStack) -> None:
    from framex.driver.ingress import APIIngress, app

    # Each process has its own load-time registry and executes the entrypoint once.
    async def report(endpoint: str, data: dict[str, Any]) -> None:
        result = await client.post(f"{url}/{endpoint}", headers={KEY_HEADER: key}, json=data)
        result.raise_for_status()

    _manager.load_plugins([module])
    plugin = get_plugin(module.rsplit(".", 1)[-1])
    if not plugin or not plugin.deployments:
        if not plugin and module.startswith("framex.plugins."):
            from framex.plugin.preflight import find_source_spec

            if find_source_spec(module) is None:
                await report("missing", {})
        raise RuntimeError("Plugin import failed or no deployments registered")
    apis = get_http_plugin_apis()
    manifest = _manifest(plugin, apis)

    await report("manifest", manifest.model_dump())
    clients = await forward_clients(stack) if manifest.required else iter(())
    dependencies = _Dependencies(client, url, key, clients)
    remote_apis: dict[str, PluginApi] = {}
    remote_handles = {}
    for path in plugin.required_remote_apis:
        if api := _manager.get_api(path):
            remote_apis[path] = api
        else:
            remote_apis[path] = PluginApi(api=path, deployment_name=path, func_name="invoke")
            remote_handles[path] = SimpleNamespace(invoke=partial(dependencies.call, path))

    deployments = [
        get_adapter().bind(dep.deployment, config=plugin.config, remote_apis=remote_apis) for dep in plugin.deployments
    ]
    ingress = APIIngress(deployments, apis)
    ingress.deployments_dict.update(remote_handles)
    if len(app.routes) != len(apis):
        raise RuntimeError("Plugin route registration failed")

    async def register(name: str) -> None:
        await report("register", {"name": name})

    async def call_owner(name: str, arguments: dict[str, Any]) -> str:
        return str(await invoke(client, url, key, PROXY_FUNC_HTTP_PATH, {"name": name, "arguments": arguments}))

    proxy = None
    if module == "framex.plugins.proxy":
        proxy = ingress.deployments_dict[PROXY_PLUGIN_NAME]
        await stack.enter_async_context(proxy.client)
        if settings.server.enable_proxy:
            proxy.local_function_call = call_owner
    elif settings.server.enable_proxy:
        proxy = ProxyHandle(partial(invoke, client, url, key), register)
        ingress.deployments_dict[PROXY_PLUGIN_NAME] = proxy

    await report("starting", {})
    token = set_current_remote_apis(remote_apis)
    try:
        await asyncio.gather(*(deployment.on_start() for deployment in deployments))
    finally:
        reset_current_remote_apis(token)

    # Proxy routes materialize during on_start, including hidden function routes.
    routes = [
        RouteInfo(
            path=route.path,
            methods=sorted(route.methods or []),
            stream=route.response_class is StreamingResponse,
            auth_keys=None,
        )
        for route in app.routes[len(apis) :]
        if isinstance(route, APIRoute)
    ]
    schema = get_openapi(title="FrameX", version="1", routes=app.routes, tags=app.state.tags_metadata_map)
    async with serve_private(_gateway(app, apis, dependencies, proxy)) as address:
        result = StartupResult(port=int(address.rsplit(":", 1)[1]), openapi=schema, routes=routes)
        await report("ready", result.model_dump())
        await asyncio.Event().wait()


async def main(config: dict[str, Any]) -> None:
    settings.server.engine = config["engine"]
    settings.server.enable_proxy = config["enable_proxy"]
    settings.server.legal_proxy_code = config["legal_proxy_code"]
    settings.plugins = config["plugins"]
    settings.cache = type(settings.cache).model_validate(config["cache"])
    # The host checks credentials. Only the path rules are needed for OpenAPI.
    settings.auth.rules = {path: [] for path in config["protected_paths"]}
    task = asyncio.current_task()
    if sys.platform != "win32" and task:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    async with loopback_client() as client, AsyncExitStack() as stack:
        await _start(config["module"], config["url"], config["key"], client, stack)


def run(config: dict[str, Any]) -> None:
    try:
        asyncio.run(main(config))
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("Isolated plugin failed")
        sys.exit(1)


if __name__ == "__main__":
    run(json.load(sys.stdin))
