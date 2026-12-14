"""Exercise the real subprocess boundary in a clean host interpreter."""

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

import framex
from framex.config import settings
from framex.consts import PROXY_FUNC_HTTP_PATH
from framex.driver._forward import forward_route
from framex.driver._loopback import KEY_HEADER, PEER_HEADER, RouteInfo, authorized_peer, peer_token
from framex.driver._worker import _Dependencies
from framex.utils import cache_decode, cache_encode

_COMMON = """
import asyncio
import signal
import time
from fastapi import UploadFile
from pydantic import BaseModel
from framex import BasePlugin, PluginMetadata, on_register, on_request

__plugin_meta__ = PluginMetadata(name=__name__, version="1", description="Example",
    author="test", url="https://example.test/plugin")
"""

_PROVIDER = """
import sys

assert "framex.driver.application" not in sys.modules
assert "framex.driver.auth" not in sys.modules
assert "framex.repository" not in sys.modules

class Payload(BaseModel):
    value: int

@on_register()
class Provider(BasePlugin):
    async def on_start(self):
        self.initialized = True

    @on_request("/provider", methods=["POST"])
    async def provider(self, data: Payload):
        assert self.initialized
        return data.value + 1

    @on_request("/upload", methods=["POST"], raw_response=True)
    async def upload(self, item: UploadFile):
        return {"content": (await item.read()).decode()}

    @on_request("/stream", stream=True)
    async def stream(self):
        yield "event: hello\\ndata: 1\\n\\n"
        yield "event: finish\\ndata: 2\\n\\n"
"""

_CONSUMER = """
import os
from functools import wraps
from framex import on_proxy, register_proxy_func

__plugin_meta__.required_remote_apis = ["/api/v1/provider", "/api/v1/echo"]

class Session:
    def __init__(self):
        self.pid = os.getpid()

class Lookup(BaseModel):
    value: int

def inject_session(name):
    def decorate(func):
        @wraps(func)
        async def wrapped(**kwargs):
            kwargs.setdefault(name, Session())
            return await func(**kwargs)
        return wrapped
    return decorate

@on_proxy()
@inject_session("primary")
@inject_session("secondary")
async def owner_pid(primary: Session, secondary: Session, lookup: Lookup, **kwargs):
    return [isinstance(primary, Session), secondary.pid, lookup.value]

@on_register()
class Consumer(BasePlugin):
    async def on_start(self):
        await register_proxy_func(owner_pid)

    @on_request("/consumer")
    async def consumer(self, value: int):
        result = await self._call_remote_api("/api/v1/provider", data={"value": value})
        return await self._call_remote_api("/api/v1/echo", message=str(result))
"""

_FAILURE = """
@on_register()
class Broken(BasePlugin):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if __name__.endswith(".constructor"):
            time.sleep(120)

    async def on_start(self):
        if __name__.endswith(".blocked"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            time.sleep(120)
        if __name__.endswith(".retrying"):
            while True:
                await asyncio.sleep(0.02)
        raise RuntimeError("private-initialization-detail")

    @on_request("/" + __name__.split(".")[-1])
    async def broken(self):
        return "unreachable"
"""


def _check_isolation(plugins: Path) -> None:
    settings.server.plugin_startup_timeout = 8
    settings.plugins["proxy"] = {}
    settings.auth.rules = {"/api/v1/provider": ["sample-api-key"], PROXY_FUNC_HTTP_PATH: ["sample-api-key"]}
    app = framex.run(
        load_plugins=[str(plugins)],
        load_builtin_plugins=["echo", "proxy", "not_installed"],
        enable_proxy=True,
        test_mode=True,
    )
    assert app is not None
    preloader = None
    with TestClient(app) as client:
        workers = app.state.plugin_supervisor.workers.copy()
        assert len(workers) == 12
        assert all(w.module not in sys.modules for w in workers.values())
        assert client.get("/health").json() == "ok"
        deadline = time.monotonic() + 16
        while time.monotonic() < deadline:
            if all(workers[name].available for name in ("echo", "proxy", "provider", "consumer")) and all(
                workers[name].stage != "import" for name in ("constructor", "blocked", "retrying")
            ):
                break
            time.sleep(0.05)
        assert workers["echo"].available
        assert workers["proxy"].available
        assert workers["provider"].available
        assert workers["consumer"].available
        if settings.server.engine == "forkserver":
            pids = [workers[name].process.pid for name in ("provider", "consumer", "echo", "proxy")]
            assert all(os.getpgid(pid) == pid for pid in pids)
            parents = {int(Path(f"/proc/{pid}/stat").read_text().split()[3]) for pid in pids}
            assert len(parents) == 1
            preloader = parents.pop()
            assert preloader != os.getpid()
        for name in ("constructor", "blocked", "retrying"):
            assert workers[name].info.status == "STARTING"
            assert client.get(f"/api/v1/{name}").status_code == 503
        assert client.get("/api/v1/importing").status_code == 404
        assert client.get("/health").json() == "ok"
        assert client.get("/api/v1/consumer?value=4").json()["data"] == "5"

        provider = workers["provider"]
        consumer = workers["consumer"]
        echo = workers["echo"]
        assert {provider.info.plugin_id, echo.info.plugin_id} <= consumer.peers
        with TestClient(app.state.plugin_supervisor._control()) as control:
            auth = {KEY_HEADER: consumer.key}
            for path in ("/api/v1/upload", PROXY_FUNC_HTTP_PATH):
                assert control.post("/resolve", headers=auth, json={"path": path}).status_code == 403
            peer = control.post("/resolve", headers=auth, json={"path": "/api/v1/echo"}).json()
        assert peer["url"] == echo.url
        assert echo.key not in str(peer)
        credential = {PEER_HEADER: peer["token"]}
        payload = {"path": "/api/v1/echo", "kwargs": {"message": "ok"}}
        with httpx.Client(headers=credential, trust_env=False) as direct:
            assert direct.post(f"{echo.url}/invoke", json=payload).json() == "ok"
            assert direct.get(f"{echo.url}/health").status_code == 403
            assert direct.get(f"{echo.url}/api/v1/echo?message=ok").status_code == 403
            assert direct.post(f"{echo.url}/revoke", json={"peer": consumer.peer_id}).status_code == 403
            assert direct.post(f"{provider.url}/invoke", json=payload).status_code == 403
            for path in (PROXY_FUNC_HTTP_PATH, "/api/v1/upload"):
                assert direct.post(f"{echo.url}/invoke", json={**payload, "path": path}).status_code == 403
        headers = {"Authorization": "sample-api-key"}
        body = {
            "func_name": cache_encode("plugins.consumer.owner_pid"),
            "data": cache_encode({"lookup": {"value": "7"}}),
        }
        response = client.post(PROXY_FUNC_HTTP_PATH, headers=headers, json=body)
        assert cache_decode(response.json()["data"]) == [True, workers["consumer"].process.pid, 7]
        # Even a callback accepting **kwargs must not accept a caller-supplied session.
        override = cache_encode({"lookup": {"value": 7}, "primary": "override"})
        rejected = client.post(PROXY_FUNC_HTTP_PATH, headers=headers, json={**body, "data": override})
        assert rejected.json()["status"] == 500
        assert client.post("/api/v1/provider", json={"value": 2}).json()["status"] == 401
        assert (
            client.post(
                "/api/v1/provider",
                headers={"x-framex-worker-route": "/api/v1/provider", "x-framex-worker-internal": "1"},
                json={"value": 2},
            ).json()["status"]
            == 401
        )
        assert client.post("/api/v1/provider", headers=headers, json={"value": 2}).json()["data"] == 3
        assert client.post("/api/v1/provider", headers=headers, json={}).status_code == 422
        assert client.post("/api/v1/upload", files={"item": ("item.txt", b"ok")}).json() == {"content": "ok"}
        stream = client.get("/api/v1/stream")
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert stream.text == "event: hello\ndata: 1\n\nevent: finish\ndata: 2\n\n"

        schema = client.get("/api/v1/openapi.json").json()
        ref = schema["paths"]["/api/v1/provider"]["post"]["requestBody"]["content"]["application/json"]["schema"][
            "$ref"
        ]
        assert ref.rsplit("/", 1)[-1] in schema["components"]["schemas"]
        assert "/invoke" not in schema["paths"]
        assert PROXY_FUNC_HTTP_PATH not in schema["paths"]
        assert "sample-api-key" not in str(schema)
        assert httpx.get(f"{provider.url}/health", trust_env=False).status_code == 403
        assert len({w.process.pid for w in workers.values()}) == len(workers)
        provider.process.kill()
        while time.monotonic() < deadline and any(
            w.process.returncode is None or w.info.status not in {"TIMEOUT", "FAILED"}
            for name, w in workers.items()
            if name not in {"consumer", "echo", "proxy"}
        ):
            time.sleep(0.05)
        assert provider.info.status == "FAILED"
        assert client.post("/api/v1/provider", headers=headers, json={"value": 5}).status_code == 503
        assert client.get("/api/v1/consumer?value=1").json()["status"] == 503
        assert client.get("/api/v1/echo?message=ok").json()["data"] == "ok"
        for name in ("constructor", "blocked", "retrying", "importing"):
            assert workers[name].info.status == "TIMEOUT"
        if os.name == "posix":
            assert workers["blocked"].process.returncode == -signal.SIGKILL
        assert workers["errored"].info.status == "FAILED"
        assert workers["func"].info.status == "FAILED"
        assert workers["rejected"].info.status == "FAILED"
        assert not (plugins / "executed").exists()
        docs = client.get("/docs").text
        assert 'data-status="READY">echo</code>' in docs
        assert 'data-status="READY">proxy</code>' in docs
        assert 'data-status="FAILED">not_installed</code>' in docs
        assert "Cannot locate plugin source: framex.plugins.not_installed" in docs
        assert "TIMEOUT" in docs
        assert "Cross-process FUNC" in docs
        assert "private-initialization-detail" not in docs
        assert all(w.key not in docs and w.key not in str(schema) for w in workers.values())
        assert peer["token"] not in docs
        assert peer["token"] not in str(schema)
        assert all(w.module not in sys.modules for w in workers.values())
        workers["proxy"].process.kill()
        while workers["proxy"].info.status != "FAILED" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert workers["proxy"].info.status == "FAILED"
        assert client.post(PROXY_FUNC_HTTP_PATH, headers=headers, json=body).status_code == 503
        assert client.get("/api/v1/echo?message=ok").json()["data"] == "ok"
        consumer.process.kill()
        with httpx.Client(headers=credential, trust_env=False) as direct:
            while direct.post(f"{echo.url}/invoke", json=payload).status_code != 403:
                assert time.monotonic() < deadline
                time.sleep(0.05)
    assert all(w.process.returncode is not None for w in workers.values())
    if preloader is not None:
        assert not Path(f"/proc/{preloader}").exists()


def _check_stalled_proxy() -> None:
    # Accept a connection at the TCP layer but never answer the OpenAPI request.
    with socket.socket() as upstream:
        upstream.bind(("127.0.0.1", 0))
        upstream.listen()
        url = f"http://127.0.0.1:{upstream.getsockname()[1]}"
        settings.plugins["proxy"] = {"proxy_urls": {url: {}}}
        settings.server.plugin_startup_timeout = 4
        app = framex.run(load_builtin_plugins=["echo", "proxy"], load_plugins=[], test_mode=True)
        assert app is not None
        with TestClient(app) as client:
            workers = app.state.plugin_supervisor.workers
            proxy = workers["proxy"]
            deadline = time.monotonic() + 9
            while time.monotonic() < deadline and (not workers["echo"].available or proxy.stage != "on_start"):
                time.sleep(0.05)
            assert proxy.info.status == "STARTING"
            assert client.get("/health").json() == "ok"
            assert client.get("/api/v1/echo?message=ok").json()["data"] == "ok"
            while time.monotonic() < deadline and proxy.process.returncode is None:
                time.sleep(0.05)
            assert proxy.info.status == "TIMEOUT"
            assert proxy.process.returncode is not None
            assert 'data-status="TIMEOUT">proxy</code>' in client.get("/docs").text
            assert client.get("/api/v1/echo?message=ok").json()["data"] == "ok"


@pytest.mark.parametrize("method", ["exec", "forkserver"] if sys.platform == "linux" else ["exec"])
def test_local_isolated_processes(tmp_path, method):
    root = Path(__file__).resolve().parents[2]
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "__init__.py").write_text("")
    sources = {
        "provider": _PROVIDER,
        "consumer": _CONSUMER,
        "importing": "time.sleep(120)",
        "constructor": _FAILURE,
        "blocked": _FAILURE,
        "retrying": _FAILURE,
        "errored": _FAILURE,
        "func": '__plugin_meta__.required_remote_apis = ["echo.EchoPlugin.confess"]\n' + _FAILURE,
        "rejected": (
            'from pathlib import Path\nPath(__file__).with_name("executed").touch()\n'
            "from framex.driver.ingress import app\n"
        ),
    }
    for name, source in sources.items():
        (plugins / f"{name}.py").write_text(_COMMON + source)
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(map(str, (tmp_path, root / "src", root / "tools" / "coverage_support")))
    env["AUTH__OAUTH"] = "null"
    env["SERVER__ENGINE"] = method
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(Path(__file__).resolve()), str(plugins)],
        cwd=root,
        env=env,
        timeout=35,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("engine", ["single", "exec"])
def test_local_preload_blocked(engine, monkeypatch):
    monkeypatch.setattr(settings.server, "engine", engine)
    with pytest.raises(RuntimeError, match=r"framex\.run"):
        framex.load_plugins("example")
    with pytest.raises(RuntimeError, match=r"framex\.run"):
        framex.load_builtin_plugins("echo")


def test_peer_permission_scope():
    path = "/api/v1/example"
    expires = int(time.monotonic()) + 60
    token = peer_token("target", "caller", expires, path)
    assert authorized_peer(token, "target", path, set())
    assert not authorized_peer(token, "other", path, set())
    assert not authorized_peer(token, "target", path + "/other", set())
    assert not authorized_peer(token.replace("caller", "other"), "target", path, set())
    assert not authorized_peer(token, "target", path, {"caller"})
    assert not authorized_peer(peer_token("target", "caller", 0, path), "target", path, set())


async def test_failed_peer_call_is_not_replayed():
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/resolve":
            return httpx.Response(
                200,
                json={
                    "url": "http://target.test",
                    "target": "other",
                    "token": "scoped",
                    "expires": int(time.monotonic()) + 60,
                },
            )
        assert request.headers[PEER_HEADER] == "scoped"
        assert KEY_HEADER not in request.headers
        if len(calls) == 2:
            raise httpx.ReadError("target disconnected after processing")
        return httpx.Response(200, json="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        dependencies = _Dependencies(client, "http://host.test", "caller", iter([client] * 3))
        with pytest.raises(HTTPException) as error:
            await dependencies.call("/api/v1/update")
        assert error.value.status_code == 503
        assert calls == ["/resolve", "/invoke"]
        assert await dependencies.call("/api/v1/update") == "ok"
        assert await dependencies.call("/api/v1/update") == "ok"
        assert calls == ["/resolve", "/invoke", "/resolve", "/invoke", "/invoke"]


async def test_disconnect_before_stream_body_closes_upstream():
    async def receive():
        raise AssertionError("An empty GET needs no request stream")

    async def disconnect(message):
        assert message["type"] == "http.response.start"
        raise OSError("disconnected")

    response = httpx.Response(200, stream=httpx.ByteStream(b"data: hello\n\n"))
    worker = Mock(available=True, url="http://worker.test", key="worker")
    route = RouteInfo(path="/events", methods=["GET"], stream=True, auth_keys=None)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/events",
        "query_string": b"",
        "headers": [],
        "asgi": {"spec_version": "2.4"},
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
        endpoint = forward_route(worker, route, iter([client]))
        with pytest.raises(ClientDisconnect):
            await endpoint(scope, receive, disconnect)
        assert response.is_closed
        assert not client.is_closed


if __name__ == "__main__":
    _check_isolation(Path(sys.argv[1]))
    _check_stalled_proxy()
