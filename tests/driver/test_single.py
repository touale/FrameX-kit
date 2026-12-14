"""Exercise single-process startup with a fresh plugin registry and no developer configuration."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

_COMMON = """
import asyncio
import os
from pathlib import Path
from framex import BasePlugin, PluginMetadata, call_plugin_api, on_register, on_request
from framex.plugin.model import ApiType

__plugin_meta__ = PluginMetadata(name=__name__, version="1", description="Example",
    author="test", url="https://example.test/plugin")

def record(event):
    with Path("startup.log").open("a") as stream:
        stream.write(event + "\\n")
"""

_PROVIDER = """
@on_register()
class First(BasePlugin):
    async def on_start(self):
        record("starting")
        await asyncio.sleep(0.03)
        self.pid = os.getpid()
        record("started")

    @on_request("/provider")
    async def provider(self):
        return self.pid

@on_register()
class Second(BasePlugin):
    async def on_start(self):
        record("second")

    @on_request(call_type=ApiType.FUNC)
    async def identity(self, value: int):
        return value
"""

_CONSUMER = """
from framex import on_proxy, register_proxy_func

@on_proxy()
async def owner():
    return os.getpid()

__plugin_meta__.required_remote_apis = ["/api/v1/provider", "alpha.Second.identity", "/api/v1/echo"]

@on_register()
class Consumer(BasePlugin):
    async def on_start(self):
        self.pid = await call_plugin_api("/api/v1/provider")
        await register_proxy_func(owner)
        record("consumer")

    @on_request("/consumer")
    async def consumer(self):
        pid = await self._call_remote_api("alpha.Second.identity", value=self.pid)
        return await self._call_remote_api("/api/v1/echo", message=str(pid))
"""

_HOST = """
import os
from pathlib import Path
from fastapi.testclient import TestClient
import framex
from framex.config import settings
from framex.consts import PROXY_FUNC_HTTP_PATH, PROXY_PLUGIN_NAME
from framex.utils import cache_decode, cache_encode

settings.server.plugin_startup_timeout = 0.001
"""


def _run(root: Path, code: str) -> None:
    repo = Path(__file__).resolve().parents[2]
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("SERVER__", "AUTH__", "PLUGINS__"))
    }
    env["PYTHONPATH"] = os.pathsep.join(map(str, (repo / "src", repo / "tools" / "coverage_support")))
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _HOST + code],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_default_engine_runs_plugins_in_order_in_host(tmp_path):
    (tmp_path / "alpha.py").write_text(_COMMON + _PROVIDER)
    (tmp_path / "consumer.py").write_text(_COMMON + _CONSUMER)
    (tmp_path / "invalid.py").write_text("from framex.driver.ingress import app")
    (tmp_path / "broken.py").write_text('raise RuntimeError("import failed")')
    _run(
        tmp_path,
        """
assert settings.server.engine == "single"
app = framex.run(test_mode=True, load_builtin_plugins=["echo", "proxy"],
                 load_plugins=["consumer", "broken", "invalid", "alpha"], enable_proxy=True)
assert app.state.plugin_supervisor is None
proxy = app.state.deployments_dict[PROXY_PLUGIN_NAME]
assert not Path("startup.log").exists()
with TestClient(app) as client:
    assert Path("startup.log").read_text().splitlines() == ["starting", "started", "second", "consumer"]
    assert client.get("/api/v1/consumer").json()["data"] == str(os.getpid())
    assert client.get("/api/v1/provider").json()["data"] == os.getpid()
    body = {"func_name": cache_encode("consumer.owner"), "data": cache_encode({})}
    assert cache_decode(client.post(PROXY_FUNC_HTTP_PATH, json=body).json()["data"]) == os.getpid()
    assert not proxy.client.is_closed
    docs = client.get("/docs").text
    for name in ("alpha", "consumer", "echo", "proxy"):
        assert f'data-status="READY">{name}</code>' in docs
    for name in ("broken", "invalid"):
        assert f'data-status="FAILED">{name}</code>' in docs
assert proxy.client.is_closed
""",
    )


@pytest.mark.parametrize("failure", ["constructor", "on_start", "dependency"])
def test_single_propagates_startup_errors(tmp_path, failure):
    (tmp_path / "config.toml").write_text('[server]\nengine = "exec"\n')
    (tmp_path / "broken.py").write_text(
        _COMMON
        + f'''
failure = "{failure}"
if failure == "dependency":
    __plugin_meta__.required_remote_apis = ["missing.Plugin.method"]

@on_register()
class Broken(BasePlugin):
    def __init__(self, **kwargs):
        if failure == "constructor":
            raise ValueError("constructor")
        super().__init__(**kwargs)

    async def on_start(self):
        raise ValueError("on_start")
'''
    )
    _run(
        tmp_path,
        f"""
assert settings.server.engine == "exec"
failure = "{failure}"
try:
    app = framex.run(engine="single", test_mode=True, enable_proxy=True,
                     load_plugins=["broken"], load_builtin_plugins=["proxy"])
except ValueError as exc:
    assert failure == str(exc) == "constructor"
except RuntimeError as exc:
    assert failure == "dependency" and "missing.Plugin.method" in str(exc)
else:
    assert failure == "on_start"
    try:
        with TestClient(app):
            raise AssertionError("startup should have failed")
    except ValueError as exc:
        assert str(exc) == "on_start"
    assert app.state.deployments_dict[PROXY_PLUGIN_NAME].client.is_closed
""",
    )
