import json
import os
import socket
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

import pytest


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_use_ray_nested_service_call_uses_remote_apis(tmp_path: Path) -> None:
    pytest.importorskip("ray")

    repo_root = Path(__file__).resolve().parents[1]
    plugin_dir = repo_root / "tests" / "ray_plugins"
    server_port = _find_free_port()
    dashboard_port = _find_free_port()
    with tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8", suffix=".json", delete=False) as output_file:
        output_path = Path(output_file.name)
    with tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8", suffix=".log", delete=False) as named_log_file:
        log_path = Path(named_log_file.name)

    launch_code = """
import asyncio
import httpx
import json
import time
from pathlib import Path

import framex
import ray
from ray import serve
from framex.consts import APP_NAME


async def main() -> None:
    plugin_dir = Path(r"__PLUGIN_DIR__")
    output_path = Path(r"__OUTPUT_PATH__")
    framex.run(
        engine="ray",
        blocking=False,
        server_host="127.0.0.1",
        server_port=__SERVER_PORT__,
        dashboard_host="127.0.0.1",
        dashboard_port=__DASHBOARD_PORT__,
        num_cpus=4,
        enable_proxy=False,
        load_builtin_plugins=["echo"],
        load_plugins=[str(plugin_dir)],
    )
    handle = serve.get_deployment_handle(
        "test_service_caller.RayServiceCallerPlugin",
        app_name=APP_NAME,
    )
    deadline = time.time() + 90.0
    last_error = None
    while time.time() < deadline:
        try:
            result = await handle.service_echo.remote(message="ray-ok")
            async with httpx.AsyncClient() as client:
                docs_response = await client.get("http://127.0.0.1:__SERVER_PORT__/docs")
                docs_response.raise_for_status()
                error_response = await client.get("http://127.0.0.1:__SERVER_PORT__/api/v1/service_error")
            output_path.write_text(
                json.dumps(
                    {
                        "result": result,
                        "plugin_status": "Plugins: 2 loaded · 1 failed" in docs_response.text,
                        "plugin_error": "RuntimeError: Ray plugin import failed" in docs_response.text,
                        "error_status": error_response.status_code,
                        "error_response": error_response.json(),
                    }
                ),
                encoding="utf-8",
            )
            return
        except Exception as exc:
            last_error = exc
            await asyncio.sleep(1)
    raise RuntimeError(f"Timed out waiting for Ray service call: {last_error!r}")


try:
    asyncio.run(main())
finally:
    try:
        serve.shutdown()
    finally:
        ray.shutdown()
"""
    launch_code = (
        launch_code.replace("__PLUGIN_DIR__", str(plugin_dir))
        .replace("__OUTPUT_PATH__", str(output_path))
        .replace("__SERVER_PORT__", str(server_port))
        .replace("__DASHBOARD_PORT__", str(dashboard_port))
    )

    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        (str(repo_root / "tools" / "coverage_support"), str(repo_root), env.get("PYTHONPATH", ""))
    )
    env["SERVER__ENGINE"] = "ray"
    # Use the test interpreter directly when Ray starts outside the uv project.
    env["RAY_ENABLE_UV_RUN_RUNTIME_ENV"] = "0"

    with log_path.open("w", encoding="utf-8") as log_file:
        proc = subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", launch_code],
            cwd=tmp_path,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )

        try:
            return_code = proc.wait(timeout=150)
            logs = log_path.read_text(encoding="utf-8", errors="replace")
            if logs:
                sys.stdout.write(logs if logs.endswith("\n") else f"{logs}\n")
            if return_code != 0:
                pytest.fail(f"Ray integration subprocess failed with code {return_code}.\n{logs}")

            payload = json.loads(output_path.read_text(encoding="utf-8"))
            assert payload["result"] == "ray-ok"
            assert payload["plugin_status"] is True
            assert payload["plugin_error"] is True
            assert payload["error_status"] == 500
            error = payload["error_response"]
            assert error.pop("timestamp")
            assert error == {
                "status": 500,
                "message": "The requested report format is invalid.",
                "code": "INTERNAL_SERVER_ERROR",
            }
        finally:
            if proc.poll() is None:
                proc.terminate()
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=10)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
            output_path.unlink(missing_ok=True)
            log_path.unlink(missing_ok=True)
