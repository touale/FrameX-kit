"""Comprehensive tests for framex.driver.application module."""

import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import Response
from fastapi.testclient import TestClient
from starlette import status
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import StreamingResponse

import framex.driver.application as application_module
from framex.config import DocsActionButtonConfig, DocsActionButtonInputConfig, OauthConfig, settings
from framex.consts import API_STR, AUTH_COOKIE_NAME, OAUTH_STATE_COOKIE_NAME
from framex.driver.application import build_openapi_description, create_fastapi_application
from framex.driver.auth import create_auth_session, create_jwt
from framex.plugin.model import RuntimePluginInfo


def test_build_openapi_description_uses_compact_runtime_status_content():
    description = build_openapi_description()

    assert description.startswith("\n**Runtime** `")
    assert "\n\n**Started At** `" in description
    assert "FrameX Version" not in description
    assert "vNone" not in description
    assert "🟢" not in description
    assert "\n---\n" not in description


class TestCreateFastAPIApplication:
    """Test suite for create_fastapi_application function."""

    def test_openapi_url_is_none_by_default(self):
        app = create_fastapi_application()
        assert app.openapi_url is None

    def test_docs_url_is_none_by_default(self):
        app = create_fastapi_application()
        assert app.docs_url is None

    def test_redirect_slashes_disabled(self):
        app = create_fastapi_application()
        assert app.router.redirect_slashes is False

    def test_cors_middleware_configured(self):
        app = create_fastapi_application()
        middleware_classes = [m.cls.__name__ for m in app.user_middleware]  # type: ignore
        assert "CORSMiddleware" in middleware_classes

    def test_docs_response_disables_caching_for_oauth(self, monkeypatch):
        monkeypatch.setattr(
            settings.auth,
            "oauth",
            OauthConfig(
                provider="gitlab",
                authorization_url="https://oauth.example.com/authorize",
                token_url="https://oauth.example.com/token",  # noqa: S106
                user_info_url="https://oauth.example.com/user",
                client_id="client",
                client_secret="secret",  # noqa: S106
                redirect_uri="/oauth/callback",
                app_url="http://test",
                jwt_secret="test-secret-with-enough-bytes-for-hs256",  # noqa
                jwt_algorithm="HS256",
            ),
        )
        app = create_fastapi_application()
        client = TestClient(app)

        session_id = create_auth_session({"username": "test"})
        token = create_jwt({"username": "test", "session_id": session_id})
        client.cookies.set(AUTH_COOKIE_NAME, token)

        response = client.get("/docs", follow_redirects=False)

        assert response.status_code == status.HTTP_200_OK
        assert response.headers["cache-control"] == "no-store"

    def test_docs_response_uses_runtime_plugin_status(self):
        app = create_fastapi_application()
        app.state.plugin_info_map = {
            "echo": RuntimePluginInfo(plugin_id="echo"),
            "proxy": RuntimePluginInfo(plugin_id="proxy"),
            "failed": RuntimePluginInfo(plugin_id="failed", load_error="ImportError: unavailable"),
        }

        response = TestClient(app).get("/docs")

        assert response.status_code == status.HTTP_200_OK
        assert "Plugins: 2 loaded · 1 failed" in response.text
        assert 'data-status="READY">echo</code>' in response.text
        assert 'data-status="READY">proxy</code>' in response.text
        assert 'data-status="FAILED">failed</code>' in response.text
        assert "ImportError: unavailable" in response.text


class TestExceptionHandlers:
    @pytest.fixture
    def app(self):
        return create_fastapi_application()

    @pytest.fixture
    def client(self, app):
        return TestClient(app, raise_server_exceptions=False)

    def test_http_exception_handler(self, app, client):
        @app.get("/test-http-exception")
        async def endpoint() -> None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Not found",
            )

        response = client.get("/test-http-exception")
        data = response.json()

        assert response.status_code == 404
        assert data["status"] == 404
        assert data["message"] == "Not found"
        assert data["is_middleware_error"] is True

    def test_general_exception_handler_returns_500(self, app, client):
        @app.get("/test-general-exception")
        async def endpoint() -> None:
            raise ValueError("Something went wrong")

        response = client.get("/test-general-exception")
        data = response.json()

        assert response.status_code == 500
        assert data["status"] == 500
        assert "Something went wrong" in data["message"]
        assert "timestamp" in data

    def test_unicode_exception_message(self, app, client):
        @app.get("/test-unicode")
        async def endpoint() -> None:
            raise RuntimeError("错误信息 你好 🌍")

        response = client.get("/test-unicode")
        data = response.json()

        assert response.status_code == 500
        assert "你好" in data["message"]
        assert "🌍" in data["message"]


class TestLogResponseMiddleware:
    @pytest.fixture
    def app(self):
        return create_fastapi_application()

    @pytest.fixture
    def client(self, app):
        return TestClient(app, raise_server_exceptions=False)

    def test_api_response_wrapped(self, app, client):
        @app.get(f"{API_STR}/test-wrap")
        async def endpoint() -> Any:
            return {"result": "ok"}

        response = client.get(f"{API_STR}/test-wrap")
        data = response.json()

        assert response.status_code == 200
        assert data["status"] == 200
        assert data["message"] == "success"
        assert data["data"] == {"result": "ok"}
        assert "timestamp" in data

    def test_api_response_wrapped_preserves_headers(self, app, client):
        @app.get(f"{API_STR}/test-wrap-headers")
        async def endpoint(response: Response) -> Any:
            response.headers["X-FrameX-Cache-Key"] = "abc"
            response.headers["X-FrameX-Cache-Status"] = "MISS"
            response.headers["X-Custom-Header"] = "custom"
            return {"result": "ok"}

        response = client.get(f"{API_STR}/test-wrap-headers")

        assert response.status_code == 200
        assert response.headers["x-framex-cache-key"] == "abc"
        assert response.headers["x-framex-cache-status"] == "MISS"
        assert response.headers["x-custom-header"] == "custom"
        assert response.json()["data"] == {"result": "ok"}

    def test_stream_validation_error_returns_sse_error(self, app, client):
        @app.get(f"{API_STR}/test-stream-validation", response_class=StreamingResponse)
        async def endpoint(message: str) -> StreamingResponse:
            return StreamingResponse(iter([message]), media_type="text/event-stream")

        response = client.get(f"{API_STR}/test-stream-validation")

        assert response.status_code == 422
        assert response.headers["content-type"].startswith("text/event-stream")
        assert "event: error" in response.text
        assert '"status": 422' in response.text
        assert "Request validation failed" in response.text
        assert "message" in response.text

    def test_non_stream_validation_error_keeps_json_wrapper(self, app, client):
        @app.get(f"{API_STR}/test-json-validation")
        async def endpoint(message: str) -> dict[str, str]:
            return {"message": message}

        response = client.get(f"{API_STR}/test-json-validation")
        data = response.json()

        assert response.status_code == 422
        assert response.headers["content-type"].startswith("application/json")
        assert data["status"] == 422
        assert data["message"] == "unexpected code"
        assert data["data"]["detail"][0]["loc"] == ["query", "message"]


class TestDocsActionButtons:
    @staticmethod
    def _get_invoke_endpoint(app) -> Any:
        return next(
            route.endpoint
            for route in app.routes
            if getattr(route, "path", "") == "/docs/action-buttons/{button_index}/invoke"
        )

    @staticmethod
    def _get_open_endpoint(app) -> Any:
        return next(
            route.endpoint
            for route in app.routes
            if getattr(route, "path", "") == "/docs/action-buttons/{button_index}/open"
            and "POST" in getattr(route, "methods", set())
        )

    @staticmethod
    def _get_open_window_endpoint(app) -> Any:
        return next(
            route.endpoint
            for route in app.routes
            if getattr(route, "path", "") == "/docs/action-buttons/{button_index}/open"
            and "GET" in getattr(route, "methods", set())
        )

    @staticmethod
    def _build_request(auth_token: str | None = None) -> Request:
        headers = []
        if auth_token:
            headers.append((b"cookie", f"{AUTH_COOKIE_NAME}={auth_token}".encode()))
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/docs/action-buttons/0/invoke",
                "headers": headers,
            }
        )

    @staticmethod
    def _build_oauth_request(monkeypatch, username: str) -> Request:
        monkeypatch.setattr(
            settings.auth,
            "oauth",
            OauthConfig(jwt_secret="test-secret-with-enough-bytes-for-hs256", jwt_algorithm="HS256"),  # noqa: S106
        )
        session_id = create_auth_session({"username": username})
        token = create_jwt({"session_id": session_id, "username": username})
        return TestDocsActionButtons._build_request(token)

    @staticmethod
    def _patch_fake_http_client(monkeypatch) -> dict[str, Any]:
        captured_request: dict[str, Any] = {}

        class FakeResponse:
            is_success = True
            status_code = 200
            text = "ok"

        class FakeClient:
            def __init__(self, timeout: float):
                captured_request["timeout"] = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
                captured_request.update({"method": method, "url": url, "kwargs": kwargs})
                return FakeResponse()

        monkeypatch.setattr(application_module.httpx, "AsyncClient", FakeClient)
        return captured_request

    @pytest.mark.asyncio
    async def test_invoke_form_action_button_merges_body_inputs(self, monkeypatch):
        captured_request: dict[str, Any] = {}

        class FakeResponse:
            is_success = True
            status_code = 201
            text = "created"

        class FakeClient:
            def __init__(self, timeout: float):
                captured_request["timeout"] = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
                captured_request.update({"method": method, "url": url, "kwargs": kwargs})
                return FakeResponse()

        monkeypatch.setattr(application_module.httpx, "AsyncClient", FakeClient)
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Trigger CI",
                    url="https://example.test/trigger",
                    method="POST",
                    auth={"type": "none"},
                    body_type="form",
                    body={
                        "token": "secret-token",
                        "ref": "test-ci",
                        "variables[PACKAGE_NAME]": "task-decomposer",
                    },
                    inputs=[
                        DocsActionButtonInputConfig(
                            name="variables[PACKAGE_VERSION]",
                            label="Package Version",
                            required=True,
                        )
                    ],
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())
        response = await endpoint(
            0,
            self._build_request(),
            {"inputs": {"variables[PACKAGE_VERSION]": "0.0.8"}},
        )

        assert response.status_code == status.HTTP_200_OK
        assert captured_request == {
            "method": "POST",
            "url": "https://example.test/trigger",
            "timeout": 30.0,
            "kwargs": {
                "headers": {},
                "params": {},
                "data": {
                    "token": "secret-token",
                    "ref": "test-ci",
                    "variables[PACKAGE_NAME]": "task-decomposer",
                    "variables[PACKAGE_VERSION]": "0.0.8",
                },
            },
        }

    @pytest.mark.asyncio
    async def test_invoke_get_action_button_merges_query_inputs(self, monkeypatch):
        captured_request: dict[str, Any] = {}

        class FakeResponse:
            is_success = True
            status_code = 200
            text = '{"message":"asd"}'

        class FakeClient:
            def __init__(self, timeout: float):
                captured_request["timeout"] = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
                captured_request.update({"method": method, "url": url, "kwargs": kwargs})
                return FakeResponse()

        monkeypatch.setattr(application_module.httpx, "AsyncClient", FakeClient)
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Echo",
                    url="http://localhost:11000/api/v1/echo",
                    method="GET",
                    timeout=12.5,
                    auth={"type": "none"},
                    headers={"accept": "application/json", "Authorization": "888"},
                    inputs=[
                        DocsActionButtonInputConfig(
                            name="message",
                            label="Message",
                            required=True,
                            target="query",
                        )
                    ],
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())
        response = await endpoint(0, self._build_request(), {"inputs": {"message": "asd"}})

        assert response.status_code == status.HTTP_200_OK
        assert captured_request == {
            "method": "GET",
            "url": "http://localhost:11000/api/v1/echo",
            "timeout": 12.5,
            "kwargs": {
                "headers": {"accept": "application/json", "Authorization": "888"},
                "params": {"message": "asd"},
            },
        }

    @pytest.mark.asyncio
    async def test_invoke_action_button_rejects_missing_required_input(self, monkeypatch):
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Echo",
                    url="http://localhost:11000/api/v1/echo",
                    auth={"type": "none"},
                    inputs=[
                        DocsActionButtonInputConfig(
                            name="message",
                            label="Message",
                            required=True,
                            target="query",
                        )
                    ],
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())

        with pytest.raises(HTTPException) as exc_info:
            await endpoint(0, self._build_request(), {"inputs": {"message": ""}})

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail == "Missing required inputs: Message"

    @pytest.mark.asyncio
    async def test_invoke_action_button_rejects_missing_oauth_session(self, monkeypatch):
        monkeypatch.setattr(
            settings.auth,
            "oauth",
            OauthConfig(jwt_secret="test-secret-with-enough-bytes-for-hs256", jwt_algorithm="HS256"),  # noqa: S106
        )
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Echo",
                    url="http://localhost:11000/api/v1/echo",
                    auth={"type": "oauth"},
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())

        with pytest.raises(HTTPException) as exc_info:
            await endpoint(0, self._build_request(), {"inputs": {}})

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert exc_info.value.detail == "OAuth authentication required"
        assert exc_info.value.headers is not None
        assert "X-FrameX-OAuth-Redirect" in exc_info.value.headers
        redirect_state = parse_qs(urlparse(exc_info.value.headers["X-FrameX-OAuth-Redirect"]).query)["state"][0]
        assert redirect_state != "/docs"
        assert OAUTH_STATE_COOKIE_NAME in exc_info.value.headers["Set-Cookie"]

    @pytest.mark.asyncio
    async def test_invoke_action_button_allows_oauth_wildcard_user(self, monkeypatch):
        captured_request = self._patch_fake_http_client(monkeypatch)
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Echo",
                    url="http://localhost:11000/api/v1/echo",
                    auth={"type": "oauth", "allowed_usernames": ["*"]},
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())
        response = await endpoint(0, self._build_oauth_request(monkeypatch, "anyone"), {"inputs": {}})

        assert response.status_code == status.HTTP_200_OK
        assert captured_request["url"] == "http://localhost:11000/api/v1/echo"

    @pytest.mark.asyncio
    async def test_invoke_action_button_rejects_oauth_user_not_in_whitelist(self, monkeypatch):
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Echo",
                    url="http://localhost:11000/api/v1/echo",
                    auth={"type": "oauth", "allowed_usernames": ["alice"]},
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())

        with pytest.raises(HTTPException) as exc_info:
            await endpoint(0, self._build_oauth_request(monkeypatch, "bob"), {"inputs": {}})

        assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
        assert exc_info.value.detail == "User is not allowed"

    @pytest.mark.asyncio
    async def test_invoke_action_button_rejects_wrong_password(self, monkeypatch):
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Echo",
                    url="http://localhost:11000/api/v1/echo",
                    auth={"type": "password", "password": "secret"},
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())

        with pytest.raises(HTTPException) as exc_info:
            await endpoint(0, self._build_request(), {"inputs": {}, "auth": {"password": "wrong"}})

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert exc_info.value.detail == "Invalid action password"

    @pytest.mark.asyncio
    async def test_invoke_action_button_allows_correct_password(self, monkeypatch):
        captured_request = self._patch_fake_http_client(monkeypatch)
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Echo",
                    url="http://localhost:11000/api/v1/echo",
                    auth={"type": "password", "password": "secret"},
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())
        response = await endpoint(0, self._build_request(), {"inputs": {}, "auth": {"password": "secret"}})

        assert response.status_code == status.HTTP_200_OK
        assert captured_request["url"] == "http://localhost:11000/api/v1/echo"

    @pytest.mark.asyncio
    async def test_invoke_rejects_link_action_button(self, monkeypatch):
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="View Logs",
                    url="https://logs.example.test/project/1",
                    method="LINK",
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())

        with pytest.raises(HTTPException) as exc_info:
            await endpoint(0, self._build_request(), {"inputs": {}})

        assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
        assert exc_info.value.detail == "Docs action button is a link"

    @pytest.mark.asyncio
    async def test_open_link_action_button_returns_url_without_auth(self, monkeypatch):
        link_url = "https://logs.example.test/project/1"
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="View Logs",
                    url=link_url,
                    method="LINK",
                )
            ],
        )

        endpoint = self._get_open_endpoint(create_fastapi_application())
        response = await endpoint(0, self._build_request(), {})

        assert response.status_code == status.HTTP_200_OK
        assert json.loads(response.body) == {"open_url": link_url}

    @pytest.mark.asyncio
    async def test_open_link_action_button_rejects_non_link_button(self, monkeypatch):
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Echo",
                    url="http://localhost:11000/api/v1/echo",
                    method="GET",
                )
            ],
        )

        endpoint = self._get_open_endpoint(create_fastapi_application())

        with pytest.raises(HTTPException) as exc_info:
            await endpoint(0, self._build_request(), {})

        assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
        assert exc_info.value.detail == "Docs action button is not a link"

    @pytest.mark.asyncio
    async def test_open_link_action_button_requires_oauth_session(self, monkeypatch):
        monkeypatch.setattr(
            settings.auth,
            "oauth",
            OauthConfig(jwt_secret="test-secret-with-enough-bytes-for-hs256", jwt_algorithm="HS256"),  # noqa: S106
        )
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="View Logs",
                    url="https://logs.example.test/project/1",
                    method="LINK",
                    auth={"type": "oauth"},
                )
            ],
        )

        endpoint = self._get_open_endpoint(create_fastapi_application())

        with pytest.raises(HTTPException) as exc_info:
            await endpoint(0, self._build_request(), {})

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert exc_info.value.detail == "OAuth authentication required"
        assert exc_info.value.headers is not None
        assert "X-FrameX-OAuth-Redirect" in exc_info.value.headers
        redirect_state = parse_qs(urlparse(exc_info.value.headers["X-FrameX-OAuth-Redirect"]).query)["state"][0]
        assert redirect_state != "/docs"
        assert OAUTH_STATE_COOKIE_NAME in exc_info.value.headers["Set-Cookie"]

    @pytest.mark.asyncio
    async def test_open_link_action_button_rejects_oauth_user_not_in_whitelist(self, monkeypatch):
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="View Logs",
                    url="https://logs.example.test/project/1",
                    method="LINK",
                    auth={"type": "oauth", "allowed_usernames": ["alice"]},
                )
            ],
        )

        endpoint = self._get_open_endpoint(create_fastapi_application())

        with pytest.raises(HTTPException) as exc_info:
            await endpoint(0, self._build_oauth_request(monkeypatch, "bob"), {})

        assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN
        assert exc_info.value.detail == "User is not allowed"

    @pytest.mark.asyncio
    async def test_open_link_action_button_allows_oauth_wildcard_user(self, monkeypatch):
        link_url = "https://logs.example.test/project/1"
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="View Logs",
                    url=link_url,
                    method="LINK",
                    auth={"type": "oauth", "allowed_usernames": ["*"]},
                )
            ],
        )

        endpoint = self._get_open_endpoint(create_fastapi_application())
        response = await endpoint(0, self._build_oauth_request(monkeypatch, "anyone"), {})

        assert response.status_code == status.HTTP_200_OK
        assert json.loads(response.body) == {"open_url": link_url}

    @pytest.mark.asyncio
    async def test_open_link_action_button_window_redirects_for_oauth_user(self, monkeypatch):
        link_url = "https://logs.example.test/project/1"
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="View Logs",
                    url=link_url,
                    method="LINK",
                    auth={"type": "oauth", "allowed_usernames": ["*"]},
                )
            ],
        )

        endpoint = self._get_open_window_endpoint(create_fastapi_application())
        response = await endpoint(0, self._build_oauth_request(monkeypatch, "anyone"), "")

        assert response.status_code == status.HTTP_302_FOUND
        assert response.headers["location"] == link_url

    @pytest.mark.asyncio
    async def test_open_link_action_button_rejects_wrong_password(self, monkeypatch):
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="View Logs",
                    url="https://logs.example.test/project/1",
                    method="LINK",
                    auth={"type": "password", "password": "secret"},
                )
            ],
        )

        endpoint = self._get_open_endpoint(create_fastapi_application())

        with pytest.raises(HTTPException) as exc_info:
            await endpoint(0, self._build_request(), {"auth": {"password": "wrong"}})

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert exc_info.value.detail == "Invalid action password"

    @pytest.mark.asyncio
    async def test_open_link_action_button_allows_correct_password(self, monkeypatch):
        link_url = "https://logs.example.test/project/1"
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="View Logs",
                    url=link_url,
                    method="LINK",
                    auth={"type": "password", "password": "secret"},
                )
            ],
        )

        endpoint = self._get_open_endpoint(create_fastapi_application())
        response = await endpoint(0, self._build_request(), {"auth": {"password": "secret"}})

        assert response.status_code == status.HTTP_200_OK
        assert json.loads(response.body) == {"open_url": link_url}

    @pytest.mark.asyncio
    async def test_invoke_action_button_returns_open_url_from_response_json(self, monkeypatch):
        pipeline_url = "http://gitlab.example.test/project/-/pipelines/35389"

        class FakeResponse:
            is_success = True
            status_code = 201
            text = json.dumps({"web_url": pipeline_url})

        class FakeClient:
            def __init__(self, timeout: float):
                self.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa
                return FakeResponse()

        monkeypatch.setattr(application_module.httpx, "AsyncClient", FakeClient)
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Trigger CI",
                    url="https://example.test/trigger",
                    auth={"type": "none"},
                    response_open_url="web_url",
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())
        response = await endpoint(0, self._build_request(), {"inputs": {}})

        assert response.status_code == status.HTTP_200_OK
        assert json.loads(response.body)["open_url"] == pipeline_url

    @pytest.mark.asyncio
    async def test_invoke_action_button_returns_open_url_from_nested_response_path(self, monkeypatch):
        user_url = "https://gitlab.example.test/touale"

        class FakeResponse:
            is_success = True
            status_code = 201
            text = json.dumps({"user": {"web_url": user_url}})

        class FakeClient:
            def __init__(self, timeout: float):
                self.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa
                return FakeResponse()

        monkeypatch.setattr(application_module.httpx, "AsyncClient", FakeClient)
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Trigger CI",
                    url="https://example.test/trigger",
                    auth={"type": "none"},
                    response_open_url="user.web_url",
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())
        response = await endpoint(0, self._build_request(), {"inputs": {}})

        assert response.status_code == status.HTTP_200_OK
        assert json.loads(response.body)["open_url"] == user_url

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response_text",
        [
            "created",
            json.dumps({"web_url": "/project/-/pipelines/35389"}),
            json.dumps({"web_url": "javascript:alert(1)"}),
            json.dumps({"web_url": 35389}),
            json.dumps({"pipeline": {"url": "https://gitlab.example.test/pipeline"}}),
        ],
    )
    async def test_invoke_action_button_ignores_invalid_open_url_response(self, monkeypatch, response_text: str):
        class FakeResponse:
            is_success = True
            status_code = 201
            text = response_text

        class FakeClient:
            def __init__(self, timeout: float):
                self.timeout = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa
                return FakeResponse()

        monkeypatch.setattr(application_module.httpx, "AsyncClient", FakeClient)
        monkeypatch.setattr(
            settings.docs,
            "action_buttons",
            [
                DocsActionButtonConfig(
                    title="Trigger CI",
                    url="https://example.test/trigger",
                    auth={"type": "none"},
                    response_open_url="web_url",
                )
            ],
        )

        endpoint = self._get_invoke_endpoint(create_fastapi_application())
        response = await endpoint(0, self._build_request(), {"inputs": {}})
        data = json.loads(response.body)

        assert response.status_code == status.HTTP_200_OK
        assert data["body"] == response_text
        assert data["open_url"] is None


@pytest.mark.parametrize("engine", ["single", "exec", "ray"])
def test_lifespan_without_plugins(monkeypatch, engine):
    monkeypatch.setattr(settings.server, "engine", engine)
    with TestClient(create_fastapi_application()) as client:
        assert client.get("/health").json() == "ok"
