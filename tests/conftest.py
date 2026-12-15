import time
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

import pytest
from anyio.from_thread import start_blocking_portal
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic_settings import DotEnvSettingsSource, TomlConfigSettingsSource

# Bootstrap from pytest.ini's environment without merging developer config files.
# Restore the readers immediately so configuration tests still exercise real files.
with (
    patch.object(TomlConfigSettingsSource, "_read_files", return_value={}),
    patch.object(DotEnvSettingsSource, "_read_env_files", return_value={}),
):
    import framex
    from framex.config import settings

from framex.driver._loopback import serve_private
from tests.mock import mock_repository_fetch_json, upstream

TEST_AUTH_RULES = {
    "/api/v1/openapi.json": ["i_am_docs_key"],
    "/api/v1/echo": ["i_am_general_auth_keys"],
    "/api/v1/proxy/remote": ["i_am_local_proxy_auth_keys"],
}


@pytest.fixture(autouse=True)
def reset_runtime_state(monkeypatch):
    import framex.adapter as adapter_module

    adapter_module._adapter = None
    monkeypatch.setattr(settings.server, "engine", "exec")
    yield
    adapter_module._adapter = None


@pytest.fixture(scope="module")
def vcr_config():
    return {
        "record_mode": "new_episodes",  # new_episodes
        "filter_headers": ["authorization", "api-key"],
        "ignore_hosts": ["testserver"],
        "match_on": ["uri", "method", "body", "path", "query"],
        "allow_playback_repeats": True,
    }


@pytest.fixture(scope="module")
def disable_recording(request):
    return settings.test.disable_record_request


@pytest.fixture(scope="session", autouse=True)
def test_app() -> Generator:
    with (
        patch(
            "framex.repository.providers.base.RepositoryVersionProvider.fetch_json",
            new=staticmethod(mock_repository_fetch_json),
        ),
        patch.object(settings.auth, "oauth", None),
        patch.object(settings.auth, "rules", TEST_AUTH_RULES.copy()),
        start_blocking_portal() as portal,
        portal.wrap_async_context_manager(serve_private(upstream)) as url,
    ):
        proxy = settings.plugins["proxy"]
        proxy["proxy_urls"] = {
            url: {
                "enable": [
                    "/api/v1/echo",
                    "/api/v1/proxy/mock/*",
                    "/proxy/mock/get",
                    "/proxy/mock/post",
                    "/proxy/mock/post_model",
                    "/proxy/mock/upload",
                    "/proxy/mock/auth/*",
                ]
            }
        }
        proxy["proxy_functions"] = {url: ["tests.test_plugins.remote_exchange_key_value"]}
        yield framex.run(test_mode=True, load_plugins=["tests.plugins.invoker", "tests.plugins.alias_model"])


@pytest.fixture(scope="session")
def client(test_app: FastAPI) -> Generator:
    with TestClient(test_app, raise_server_exceptions=False) as c:
        infos = test_app.state.plugin_info_map
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and any(
            info.status in {"DISCOVERED", "STARTING"} for info in infos.values()
        ):
            time.sleep(0.05)
        assert {name: info.status for name, info in infos.items()} == {
            "echo": "READY",
            "proxy": "READY",
            "invoker": "READY",
            "alias_model": "READY",
        }
        yield c


@pytest.fixture
def runner():
    """Provide a reusable Click CLI runner."""
    return CliRunner()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    try:
        from coverage import Coverage
    except ImportError:
        return

    coverage_dir = Path(".coverage")
    if not coverage_dir.exists():
        return

    data_files = list(coverage_dir.glob(".coverage.*"))
    if not data_files:
        return

    cov = Coverage(config_file=True, data_file=str(coverage_dir / ".coverage"))
    cov.load()
    cov.combine()
    cov.save()
