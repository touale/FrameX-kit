"""Supervise local plugin workers without importing them into the public server."""

import asyncio
import json
import os
import re
import secrets
import signal
import socket
import sys
import time
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.routing import Route

from framex.config import Engine, settings
from framex.consts import PROXY_FUNC_HTTP_PATH, PROXY_PLUGIN_NAME
from framex.driver._forkserver import ForkedWorker, fork_workers
from framex.driver._forward import forward_route, merge_schema
from framex.driver._loopback import (
    INTERNAL_HEADER,
    KEY_HEADER,
    Manifest,
    Peer,
    RouteInfo,
    StartupResult,
    forward_clients,
    invoke,
    loopback_client,
    peer_token,
    serve_private,
)
from framex.driver._proxy import ProxyHandle
from framex.log import logger
from framex.plugin import call_plugin_api
from framex.plugin.model import RuntimePluginInfo
from framex.utils import cache_encode


@dataclass
class _Worker:
    module: str
    info: RuntimePluginInfo
    key: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    peer_id: str = field(default_factory=lambda: secrets.token_hex(16))
    peers: set[str] = field(default_factory=set)
    stage: str = "import"
    required: set[str] = field(default_factory=set)
    schema: dict[str, Any] = field(default_factory=dict)
    url: str = ""
    started: float = 0
    deadline: asyncio.Timeout | None = None
    process: asyncio.subprocess.Process | ForkedWorker | None = None

    def fail(self, reason: str) -> None:
        self.info.status = "FAILED"
        self.info.load_error = reason

    @property
    def available(self) -> bool:
        return self.info.status == "READY" and self.process is not None and self.process.returncode is None

    @property
    def is_proxy(self) -> bool:
        return self.module == "framex.plugins.proxy"


async def _stop(process: asyncio.subprocess.Process | ForkedWorker) -> None:
    def terminate(force: bool) -> None:
        with suppress(ProcessLookupError):
            if os.name == "posix" or isinstance(process, ForkedWorker):
                os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
            elif force:
                process.kill()
            else:
                process.terminate()

    terminate(False)
    try:
        await asyncio.wait_for(process.wait(), timeout=3)
    except (TimeoutError, asyncio.CancelledError):
        # Shutdown can overlap with a worker already in its timeout grace period.
        terminate(True)
        await process.wait()


class PluginSupervisor:
    def __init__(self, app: FastAPI, modules: dict[str, str], enable_proxy: bool):
        self.app = app
        self.modules = modules
        self.enable_proxy = enable_proxy
        self.proxy_handle = ProxyHandle(self._call_proxy, self._register_host_function)
        self.function_owners: dict[str, _Worker] = {}
        self.pending_function_route: RouteInfo | None = None
        self.remote_functions: set[str] = set()
        if enable_proxy:
            app.state.deployments_dict[PROXY_PLUGIN_NAME] = self.proxy_handle
        self.workers: dict[str, _Worker] = {}
        self.targets: dict[str, _Worker] = {}
        self.client: httpx.AsyncClient
        self.routes: list[Route] = []

    @asynccontextmanager
    async def run(self) -> AsyncGenerator[None, None]:
        for name, module in self.modules.items():
            info = RuntimePluginInfo(plugin_id=name, status="DISCOVERED")
            self.workers[name] = _Worker(module, info)
            self.app.state.plugin_info_map[name] = info
        async with AsyncExitStack() as stack, serve_private(self._control()) as url:
            self.loop = asyncio.get_running_loop()
            self.client = await stack.enter_async_context(loopback_client())
            self.forward_clients = await forward_clients(stack)
            channels = None
            if settings.server.engine is Engine.FORKSERVER:
                channels = await stack.enter_async_context(fork_workers(len(self.workers)))
            tasks = [
                asyncio.create_task(self._monitor(worker, url, channels[i] if channels else None))
                for i, worker in enumerate(self.workers.values())
            ]
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                for route in self.routes:
                    self.app.router.routes.remove(route)
                for name in self.workers:
                    del self.app.state.plugin_info_map[name]
                self.workers.clear()
                self.function_owners.clear()
                self.pending_function_route = None
                self.remote_functions.clear()
                self.routes.clear()
                self.targets.clear()

    async def _monitor(self, worker: _Worker, url: str, channel: socket.socket | None) -> None:
        loop = asyncio.get_running_loop()
        worker.started = loop.time()
        worker.info.status = "STARTING"
        timeout = settings.server.plugin_startup_timeout
        process: asyncio.subprocess.Process | ForkedWorker | None = None
        try:
            # Send credentials over a private pipe, never via argv or a public route.
            config = {
                "module": worker.module,
                "engine": settings.server.engine.value,
                "url": url,
                "key": worker.key,
                "enable_proxy": self.enable_proxy,
                "legal_proxy_code": settings.server.legal_proxy_code,
                **settings.model_dump(mode="json", include={"plugins", "cache"}),
                "protected_paths": list(settings.auth.rules),
            }
            # The authenticated readiness probe disarms the startup deadline.
            async with asyncio.timeout_at(worker.started + timeout) as deadline:
                worker.deadline = deadline
                if channel is not None:
                    process = await ForkedWorker.start(channel, config)
                else:
                    process = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-m",
                        "framex.driver._worker",
                        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
                        stdin=asyncio.subprocess.PIPE,
                        start_new_session=os.name == "posix",
                    )
                    if process.stdin is None:
                        raise RuntimeError("Worker input pipe unavailable")
                    process.stdin.write(json.dumps(config).encode())
                    await process.stdin.drain()
                    process.stdin.close()
                worker.process = process
                await process.wait()
            if not worker.info.load_error:
                worker.fail(f"Worker exited during {worker.stage}")
        except TimeoutError:
            worker.info.status = "TIMEOUT"
            worker.info.load_error = f"Initialization exceeded {timeout:g}s during {worker.stage}"
        except Exception:
            worker.fail(f"Worker failed during {worker.stage}")
            logger.exception("Plugin {} failed during {}", worker.module, worker.stage)
        finally:
            worker.deadline = None
            if process is not None:
                await _stop(process)
            if worker.info.status in {"TIMEOUT", "FAILED"}:
                await asyncio.gather(*(self._revoke(worker, self.workers[name]) for name in worker.peers))
            logger.info(
                "Plugin {} stopped during {} after {:.2f}s, status={}, exit={}",
                worker.module,
                worker.stage,
                loop.time() - worker.started,
                worker.info.status,
                process.returncode if process else None,
            )

    async def _revoke(self, worker: _Worker, peer: _Worker) -> None:
        if not peer.available:
            return
        try:
            response = await self.client.post(
                f"{peer.url}/revoke",
                headers={KEY_HEADER: peer.key, INTERNAL_HEADER: "1"},
                json={"peer": worker.peer_id},
                timeout=1,
            )
            response.raise_for_status()
        except httpx.HTTPError:
            # A blocked peer will still reject expired credentials.
            logger.warning("Could not notify {} of {} exit", peer.module, worker.module)

    def _control(self) -> FastAPI:
        control = FastAPI(openapi_url=None)
        workers = {worker.key: worker for worker in self.workers.values()}

        async def identify(request: Request) -> _Worker:
            worker = workers.get(request.headers.get(KEY_HEADER, ""))
            if worker is None or worker.info.status not in {"STARTING", "READY"}:
                raise HTTPException(403)
            return worker

        @control.post("/missing")
        async def missing(worker: Annotated[_Worker, Depends(identify)]) -> None:
            worker.fail(f"PluginPreflightError: Cannot locate plugin source: {worker.module}")

        @control.post("/manifest")
        async def register(manifest: Manifest, worker: Annotated[_Worker, Depends(identify)]) -> None:
            if worker.stage != "import":
                raise HTTPException(409)
            self._register(worker, manifest.routes)
            worker.required = set(manifest.required)
            worker.info.metadata_name = manifest.metadata_name
            worker.info.repo_url = manifest.repo_url
            worker.info.version = manifest.version
            if any(not path.startswith("/") for path in manifest.required):
                worker.fail("Cross-process FUNC dependencies are unsupported")
                raise HTTPException(422, worker.info.load_error)
            worker.stage = "construction"

        @control.post("/starting")
        async def starting(worker: Annotated[_Worker, Depends(identify)]) -> None:
            if worker.stage != "construction":
                raise HTTPException(409)
            worker.stage = "on_start"

        @control.post("/register")
        async def register_function(payload: dict[str, str], worker: Annotated[_Worker, Depends(identify)]) -> None:
            name = payload["name"]
            if not self.enable_proxy or worker.is_proxy:
                raise HTTPException(403)
            if name in self.proxy_handle.functions or self.function_owners.setdefault(name, worker) is not worker:
                raise HTTPException(409)
            self._publish_function_route()

        @control.post("/ready")
        async def ready(payload: StartupResult, worker: Annotated[_Worker, Depends(identify)]) -> None:
            if worker.stage != "on_start":
                raise HTTPException(409)
            worker.url = f"http://127.0.0.1:{payload.port}"
            response = await self.client.get(
                f"{worker.url}/health",
                headers={KEY_HEADER: worker.key, INTERNAL_HEADER: "1"},
                timeout=settings.server.plugin_startup_timeout,
            )
            response.raise_for_status()
            if not worker.deadline or worker.deadline.expired() or worker.info.status != "STARTING":
                raise HTTPException(409)
            if worker.is_proxy:
                configured = settings.plugins.get("proxy", {}).get("proxy_functions", {})
                self.remote_functions = {cache_encode(name) for names in configured.values() for name in names}
                if not (self.remote_functions or self.proxy_handle.functions or self.function_owners):
                    for spec in payload.routes:
                        if spec.path == PROXY_FUNC_HTTP_PATH:
                            self.pending_function_route = spec
                            payload.routes.remove(spec)
                            break
            self._register(worker, payload.routes)
            worker.schema = payload.openapi
            worker.deadline.reschedule(None)
            worker.info.status = "READY"
            worker.stage = "serving"
            elapsed = asyncio.get_running_loop().time() - worker.started
            logger.info("Plugin {} ready in {:.2f}s", worker.module, elapsed)

        def dependency(worker: _Worker, path: str) -> _Worker:
            if path not in worker.required or not path.startswith("/") or path == PROXY_FUNC_HTTP_PATH:
                raise HTTPException(403)
            target = self.targets.get(path)
            if not target or not target.available or (target.is_proxy and not self.enable_proxy):
                raise HTTPException(503, "Plugin unavailable")
            return target

        @control.post("/resolve")
        async def resolve(payload: dict[str, str], worker: Annotated[_Worker, Depends(identify)]) -> Peer | None:
            path = payload["path"]
            target = dependency(worker, path)
            if target.is_proxy:
                return None
            worker.peers.add(target.info.plugin_id)
            target.peers.add(worker.info.plugin_id)
            expires = int(time.monotonic()) + 60
            return Peer(
                url=target.url,
                target=target.peer_id,
                expires=expires,
                token=peer_token(target.key, worker.peer_id, expires, path),
            )

        @control.post("/invoke")
        async def dispatch(payload: dict[str, Any], worker: Annotated[_Worker, Depends(identify)]) -> Any:
            path, kwargs = payload["path"], payload["kwargs"]
            if path == PROXY_FUNC_HTTP_PATH and self.enable_proxy:
                if worker.is_proxy:
                    owner = self.function_owners.get(kwargs["name"])
                    if owner is None:
                        return await self.proxy_handle.invoke_registered(**kwargs)
                    if not owner.available:
                        raise HTTPException(503, "Plugin unavailable")
                    return await invoke(self.client, owner.url, owner.key, path, kwargs)
                if kwargs.get("func_name") not in self.remote_functions:
                    raise HTTPException(403)
                return await self._call_proxy(path, kwargs)
            target = dependency(worker, path)
            if target.is_proxy:
                return await call_plugin_api(path, **kwargs)
            return await invoke(self.client, target.url, target.key, path, kwargs)

        return control

    def _register(self, worker: _Worker, specs: list[RouteInfo]) -> None:
        def normalized(path: str) -> str:
            return re.sub(r"\{[^}]+\}", "{}", path)

        reserved = {normalized(route.path): route for route in self.app.routes if isinstance(route, Route)}
        routes = []
        replaced = []
        for spec in specs:
            if self.enable_proxy and not worker.is_proxy and spec.path == PROXY_FUNC_HTTP_PATH:
                worker.fail("Reserved proxy route")
                raise HTTPException(409)
            path = normalized(spec.path)
            if existing := reserved.get(path):
                # A concrete plugin always takes precedence over an upstream proxy.
                if worker.is_proxy:
                    continue
                owner = self.targets.get(existing.path)
                if owner is None or not owner.is_proxy:
                    worker.fail("Duplicate plugin route")
                    raise HTTPException(409)
                replaced.append(existing)
            route = forward_route(worker, spec, self.forward_clients)
            reserved[path] = route
            routes.append(route)
        for route in replaced:
            self.app.router.routes.remove(route)
            self.routes.remove(route)
            del self.targets[route.path]
        self.app.router.routes.extend(routes)
        self.routes.extend(routes)
        for route in routes:
            self.targets[route.path] = worker

    async def _register_host_function(self, name: str) -> None:
        if name in self.function_owners:
            raise RuntimeError("Proxy function already registered by a plugin")
        self._publish_function_route()

    def _publish_function_route(self) -> None:
        if self.pending_function_route:
            self._register(self.workers["proxy"], [self.pending_function_route])
            self.pending_function_route = None

    async def _call_proxy(self, path: str, kwargs: dict[str, Any]) -> Any:
        worker = self.targets.get(path)
        if not worker or not worker.is_proxy:
            raise RuntimeError(f"Proxy API {path} not found")
        if not worker.available:
            raise HTTPException(503, "Plugin unavailable")
        call = invoke(self.client, worker.url, worker.key, path, kwargs)
        if asyncio.get_running_loop() is self.loop:
            return await call
        # Host callbacks can run on a different loop from the ASGI lifespan.
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(call, self.loop))

    def merge_openapi(self, schema: dict[str, Any]) -> None:
        for name, worker in self.workers.items():
            if worker.schema:
                source = worker.schema
                if worker.is_proxy:
                    paths = {p: v for p, v in source["paths"].items() if self.targets.get(p) is worker}
                    source = {**source, "paths": paths}
                merge_schema(schema, name, source)
