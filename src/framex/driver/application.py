"""Module containing FastAPI instance related functions and classes."""

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import Body, Depends, FastAPI
from fastapi.openapi.docs import get_redoc_html
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette import status
from starlette.exceptions import HTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from framex.config import Engine, settings
from framex.consts import (
    AUTH_COOKIE_NAME,
    DOCS_URL,
    LOGOUT_URL,
    OPENAPI_URL,
    REDOC_URL,
    VERSION,
)
from framex.driver._responses import create_ingress_app
from framex.driver.auth import (
    authenticate,
    create_oauth_redirect,
    delete_auth_session,
    get_auth_payload,
    oauth_callback,
)
from framex.repository import (
    can_access_repository,
    get_latest_repository_release,
    has_newer_release_version,
    is_private_repository,
)
from framex.utils import (
    build_docs_action_button_views,
    build_logout_html,
    build_plugin_config_html,
    build_swagger_ui_html,
    collect_embedded_config_files,
    extract_docs_action_response_open_url,
    safe_error_message,
)

FRAME_START_TIME = datetime.now(tz=UTC)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

REVERSION = settings.server.reversion or os.getenv("REVERSION")


def build_openapi_description() -> str:
    started_at = FRAME_START_TIME.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")

    service_version = f"v{REVERSION}" if REVERSION else "—"
    return f"""
**Runtime** `{service_version}`

**Started At** `{started_at}`
"""


def create_fastapi_application() -> FastAPI:
    application = create_ingress_app()
    install_public_routes(application)
    return application


def install_public_routes(application: FastAPI) -> None:
    if settings.server.engine is not Engine.RAY:

        @application.get("/ping")
        async def ping() -> str:
            return "pong"

    @application.get("/health")
    async def health() -> str:
        return "ok"

    @application.get("/version")
    async def version() -> str:
        return settings.server.reversion or os.getenv("REVERSION") or "unknown"

    if settings.auth.oauth:
        application.add_api_route(
            settings.auth.oauth.redirect_uri,
            oauth_callback,
            methods=["GET"],
            include_in_schema=False,
        )

    def _get_runtime_plugin_info(plugin_id: str) -> Any | None:
        plugin_info_map = getattr(application.state, "plugin_info_map", None)
        if isinstance(plugin_info_map, dict) and plugin_id in plugin_info_map:
            return plugin_info_map[plugin_id]
        return None

    def _get_docs_action_button(button_index: int) -> Any:
        action_buttons = settings.docs.action_buttons
        if button_index < 0 or button_index >= len(action_buttons):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Docs action button not found")
        return action_buttons[button_index]

    def _check_docs_action_button_auth(
        action_button: Any,
        request: Request,
        request_payload: dict[str, Any],
    ) -> None:
        auth_payload = get_auth_payload(request)
        action_auth = action_button.auth
        if action_auth.type == "oauth":
            if auth_payload is None:
                oauth = settings.auth.oauth
                if oauth is None:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="OAuth authentication required",
                    )
                redirect_url, state_cookie = create_oauth_redirect(DOCS_URL)
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="OAuth authentication required",
                    headers={
                        "X-FrameX-OAuth-Redirect": redirect_url,
                        "Set-Cookie": state_cookie,
                    },
                )
            if (
                "*" not in action_auth.allowed_usernames
                and auth_payload.get("username") not in action_auth.allowed_usernames
            ):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User is not allowed")
        elif action_auth.type == "password":
            supplied_auth = request_payload.get("auth", {})
            if not isinstance(supplied_auth, dict) or supplied_auth.get("password") != action_auth.password:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid action password")

    @application.get(DOCS_URL, include_in_schema=False)
    async def get_documentation(_: Annotated[str, Depends(authenticate)]) -> HTMLResponse:
        response = build_swagger_ui_html(
            openapi_url=OPENAPI_URL,
            title="FrameX Docs",
            action_buttons=build_docs_action_button_views(settings.docs.action_buttons),
            show_logout=settings.auth.oauth is not None,
            plugin_infos=application.state.plugin_info_map,
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @application.post(LOGOUT_URL, include_in_schema=False)
    async def logout(request: Request) -> RedirectResponse:
        delete_auth_session(request)
        response = RedirectResponse(url=LOGOUT_URL, status_code=status.HTTP_303_SEE_OTHER)
        response.delete_cookie(AUTH_COOKIE_NAME, path="/")
        return response

    @application.get(LOGOUT_URL, include_in_schema=False)
    async def get_logout_page() -> HTMLResponse:
        return build_logout_html()

    @application.post("/docs/action-buttons/{button_index}/invoke", include_in_schema=False)
    async def invoke_docs_action_button(
        button_index: int,
        request: Request,
        payload: dict[str, Any] | None = Body(default=None),  # noqa
    ) -> JSONResponse:
        action_button = _get_docs_action_button(button_index)
        if action_button.method == "LINK":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Docs action button is a link")

        request_payload = payload or {}
        _check_docs_action_button_auth(action_button, request, request_payload)

        input_values = request_payload.get("inputs", {})
        if not isinstance(input_values, dict):
            raise HTTPException(status_code=422, detail="Invalid input payload")

        missing_inputs = [
            input_config.label or input_config.name
            for input_config in action_button.inputs
            if input_config.required and not str(input_values.get(input_config.name, "")).strip()
        ]
        if missing_inputs:
            raise HTTPException(
                status_code=422,
                detail=f"Missing required inputs: {', '.join(missing_inputs)}",
            )

        merged_query = dict(action_button.query)
        merged_body = dict(action_button.body)
        for input_config in action_button.inputs:
            if input_config.name in input_values:
                if input_config.target == "query":
                    merged_query[input_config.name] = input_values[input_config.name]
                else:
                    merged_body[input_config.name] = input_values[input_config.name]

        request_kwargs: dict[str, Any] = {"headers": action_button.headers, "params": merged_query}
        if merged_body:
            if action_button.body_type == "form":
                request_kwargs["data"] = merged_body
            else:
                request_kwargs["json"] = merged_body

        try:
            async with httpx.AsyncClient(timeout=action_button.timeout) as client:
                response = await client.request(
                    action_button.method,
                    action_button.url,
                    **request_kwargs,
                )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=safe_error_message(exc)) from exc

        response_content: dict[str, Any] = {
            "ok": response.is_success,
            "status_code": response.status_code,
            "body": response.text,
        }
        if action_button.response_open_url:
            response_content["open_url"] = extract_docs_action_response_open_url(
                response.text,
                action_button.response_open_url,
            )

        return JSONResponse(status_code=status.HTTP_200_OK, content=response_content)

    @application.post("/docs/action-buttons/{button_index}/open", include_in_schema=False)
    async def open_docs_action_button(
        button_index: int,
        request: Request,
        payload: dict[str, Any] | None = Body(default=None),  # noqa
    ) -> JSONResponse:
        action_button = _get_docs_action_button(button_index)
        if action_button.method != "LINK":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Docs action button is not a link")

        request_payload = payload or {}
        _check_docs_action_button_auth(action_button, request, request_payload)

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"open_url": action_button.url},
        )

    @application.get("/docs/action-buttons/{button_index}/open", include_in_schema=False)
    async def open_docs_action_button_window(
        button_index: int,
        request: Request,
        _: Annotated[str, Depends(authenticate)],
    ) -> RedirectResponse:
        action_button = _get_docs_action_button(button_index)
        if action_button.method != "LINK":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Docs action button is not a link")

        _check_docs_action_button_auth(action_button, request, {})
        return RedirectResponse(url=action_button.url, status_code=status.HTTP_302_FOUND)

    @application.get("/docs/plugin-config", include_in_schema=False)
    async def get_plugin_config_documentation(
        request: Request,
        plugin: str,
        _: Annotated[str, Depends(authenticate)],
    ) -> HTMLResponse:
        if not settings.auth.oauth:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Plugin config documentation requires auth"
            )

        runtime_plugin_info = _get_runtime_plugin_info(plugin)
        auth_payload = get_auth_payload(request)
        repo_url = (
            runtime_plugin_info.repo_url if runtime_plugin_info is not None and runtime_plugin_info.repo_url else ""
        )

        if not repo_url or auth_payload is None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"Repository access denied: {plugin}")

        repository_is_private = await is_private_repository(repo_url)
        if repository_is_private is not False:
            access_result = await can_access_repository(
                repo_url,
                auth_payload.get("oauth_provider"),
                auth_payload.get("oauth_access_token"),
            )
            if access_result is not True:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail=f"Repository access denied: {plugin}"
                )

        config_data = settings.plugins.get(plugin)
        if config_data is None and runtime_plugin_info is not None and runtime_plugin_info.metadata_name:
            config_data = settings.plugins.get(runtime_plugin_info.metadata_name)
        if config_data is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Plugin config not found: {plugin}")

        return build_plugin_config_html(
            config_data,
            collect_embedded_config_files(
                config_data,
                workspace_root=Path.cwd().resolve(),
                whitelist=settings.docs.embedded_config_file_whitelist,
            ),
        )

    @application.get("/docs/plugin-release", include_in_schema=False)
    async def get_plugin_release_documentation(
        plugin: str,
        _: Annotated[str, Depends(authenticate)],
    ) -> dict[str, Any]:
        runtime_plugin_info = _get_runtime_plugin_info(plugin)
        if runtime_plugin_info is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Plugin not found: {plugin}")

        current_version = runtime_plugin_info.version
        repo_url = runtime_plugin_info.repo_url or ""
        if not current_version or not repo_url:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Plugin not found: {plugin}")

        current_version = current_version if current_version.startswith("v") else f"v{current_version}"
        latest_release = await get_latest_repository_release(repo_url)
        latest_version = latest_release.version if latest_release else None
        released_at = latest_release.released_at if latest_release else None
        if not latest_version or not has_newer_release_version(current_version, latest_version):
            return {
                "has_update": False,
                "current_version": current_version,
                "latest_version": latest_version,
                "released_at": released_at,
                "repo_url": repo_url,
            }
        return {
            "has_update": True,
            "current_version": current_version,
            "latest_version": latest_version,
            "released_at": released_at,
            "repo_url": repo_url,
        }

    @application.get(REDOC_URL, include_in_schema=False)
    async def get_redoc_documentation(_: Annotated[str, Depends(authenticate)]) -> HTMLResponse:
        return get_redoc_html(openapi_url=OPENAPI_URL, title="FrameX Redoc")

    @application.get(OPENAPI_URL, include_in_schema=False)
    async def get_open_api_endpoint(_: Annotated[str, Depends(authenticate)]) -> dict[str, Any]:
        schema = get_openapi(
            title="FrameX API",
            version=VERSION,
            description=build_openapi_description(),
            routes=application.routes,
            tags=application.state.tags_metadata_map,
        )
        supervisor = getattr(application.state, "plugin_supervisor", None)
        if supervisor is not None:
            supervisor.merge_openapi(schema)
        return schema

    application.add_middleware(
        CORSMiddleware,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
