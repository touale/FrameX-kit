# Plugin Debugging & Testing

This chapter covers two practical tasks:

1. debugging plugins locally
1. testing plugins with `pytest`

## Debug Plugins Locally

The default `single` engine runs plugin imports, constructors, startup hooks and request handlers in the FastAPI process. Launch the host under your debugger and set breakpoints directly in the plugin. Start with the plugin you are debugging and its dependencies.

```toml
[server]
engine = "single"
```

FrameX waits for each startup hook to return. Breakpoints have no startup timeout. If a hook blocks indefinitely, stop the process manually.

Use `framex run --engine exec` to reproduce production isolation. Enable subprocess debugging and allow enough time in `server.plugin_startup_timeout` for startup breakpoints. On Linux, test `forkserver` separately when investigating preloading. Use `ray` for distributed integration tests.

## Build a Test App

For tests, start FrameX in test mode and return the FastAPI app.

```python
import pytest
from fastapi import FastAPI

import framex


@pytest.fixture(scope="session")
def test_app() -> FastAPI:
    app = framex.run(
        engine="single",
        test_mode=True,
        load_builtin_plugins=["echo"],
        load_plugins=["your_project.plugins.foo"],
    )
    assert app is not None
    return app
```

## Use `TestClient`

The `TestClient` context manager runs application startup and cleanup. In `single`, entering the context waits for the startup hooks. For `exec` and `forkserver`, wait for each required plugin’s `app.state.plugin_info_map[plugin_id].status` to reach `READY` with a bounded deadline. The host's `/health` endpoint can respond while plugins are starting.

```python
from typing import Generator

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="session")
def client(test_app) -> Generator[TestClient, None, None]:
    with TestClient(test_app) as test_client:
        yield test_client
```

## Example HTTP Test

```python
from fastapi.testclient import TestClient


def test_echo(client: TestClient) -> None:
    response = client.get("/api/v1/echo", params={"message": "hello"})
    assert response.status_code == 200
    assert response.json()["data"] == "hello"
```

## Test Streaming APIs

If a plugin exposes a streaming endpoint, test it with `client.stream(...)`.

```python
def test_stream(client: TestClient) -> None:
    with client.stream(
        "GET", "/api/v1/echo_stream", params={"message": "hello"}
    ) as response:
        assert response.status_code == 200
```

## Rule of Thumb

Use this simple workflow:

- debug with `engine="single"`
- test through HTTP with `framex.run(test_mode=True)`
- use a separate interpreter for each engine in integration tests
