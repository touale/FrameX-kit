import inspect
import re
from collections.abc import AsyncIterable, Callable
from typing import Any

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from starlette.concurrency import iterate_in_threadpool
from starlette.routing import Route

from framex.adapter import get_adapter
from framex.config import Engine, settings
from framex.consts import BACKEND_NAME, CACHE_STATUS_HEADER, PROXY_PLUGIN_NAME, CacheStatus
from framex.driver import api_key_header
from framex.driver._responses import create_ingress_app
from framex.driver.cache import request_cache
from framex.driver.decorator import api_ingress
from framex.driver.errors import format_plugin_error
from framex.log import setup_logger
from framex.plugin.model import ApiType, PluginApi, RuntimePluginInfo
from framex.utils import StreamEnventType, escape_tag, make_stream_event, shorten_str
from framex.utils.common import safe_error_message

if settings.server.engine is Engine.RAY:
    # Ray captures the public app when decorating APIIngress.
    from framex.driver.application import create_fastapi_application

    app = create_fastapi_application()
else:
    # Only the local host adds public routes in framex.run().
    app = create_ingress_app()


def verify_api_key(request: Request, path: str, auth_keys: list[str] | None, api_key: str | None) -> None:
    from framex.driver.auth import auth_jwt
    from framex.log import logger

    if auth_keys is not None and api_key not in auth_keys and not auth_jwt(request):
        logger.opt(colors=True).error(f"<r>Unauthorized access attempt for API({path})</r>")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=f"Invalid API Key for API({path})")


@api_ingress(app=app, name=BACKEND_NAME)
class APIIngress:
    def __init__(
        self,
        deployments: list[Any],
        plugin_apis: list["PluginApi"],
        plugin_infos: dict[str, RuntimePluginInfo] | None = None,
    ) -> None:
        setup_logger()
        app.state.ingress = self
        self.deployments_dict = {dep.deployment_name: dep for dep in deployments}
        app.state.deployments_dict = self.deployments_dict
        app.state.plugin_info_map = plugin_infos or {}
        for plugin_api in plugin_apis:
            if (
                plugin_api.api
                and (deployment := self.deployments_dict.get(plugin_api.deployment_name))
                and plugin_api.call_type
                in [
                    ApiType.HTTP,
                    ApiType.ALL,
                ]
            ):
                self.register_route(
                    plugin_api.api,
                    plugin_api.methods,
                    plugin_api.func_name,
                    plugin_api.params,
                    deployment,
                    stream=plugin_api.stream,
                    direct_output=plugin_api.raw_response,
                    tags=plugin_api.tags,
                    description=plugin_api.description,
                    **plugin_api.extend_kwargs,
                )

    def register_route(
        self,
        path: str,
        methods: list[str],
        func_name: str,
        params: list[tuple[str, type | Callable]],
        handle: Any,
        stream: bool = False,
        direct_output: bool = False,
        tags: list[str] | None = None,
        description: str | None = None,
        auth_keys: list[str] | None = None,
        include_in_schema: bool = True,
        cache: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> bool:
        from framex.log import logger

        if tags is None:
            tags = ["default"]
        if auth_keys is None:
            auth_keys = settings.auth.get_auth_keys(path)
            if auth_keys is not None:
                logger.trace(f"API({path}) with tags {tags} requires auth")
        adapter = get_adapter()

        try:
            routes: list[str] = [route.path for route in app.routes if isinstance(route, Route | APIRoute)]
            # logger.warning(f"API({path}) with tags {tags} is already registered, skipping duplicate registration.")
            methods_str = ",".join(m.upper() for m in methods)

            if path in routes:
                logger.opt(colors=True).warning(
                    f"API route already registered: {methods_str:<4} {path[:40] + '...':<45} ({handle.deployment_name})"
                )
                return False
            if (not path) or (not methods):
                raise RuntimeError(f"Api({path}) or methods({methods}) is empty")

            framex_request_param = self._internal_param_name("framex_request", params)
            framex_response_param = self._internal_param_name(
                "framex_response",
                params,
                reserved={framex_request_param},
            )
            normalize_plugin_errors = handle.deployment_name != PROXY_PLUGIN_NAME

            def _verify_api_key(request: Request, api_key: str | None = Depends(api_key_header)) -> None:
                authorized = request.scope.get("framex.authorized_route")
                if authorized is None:
                    verify_api_key(request, path, auth_keys, api_key)
                elif authorized != path:
                    raise HTTPException(status.HTTP_403_FORBIDDEN)

            async def route_handler(**request_kwargs: Any) -> Any:
                framex_request: Request = request_kwargs.pop(framex_request_param)
                framex_response: Response = request_kwargs.pop(framex_response_param)
                framex_request.state.normalize_plugin_errors = normalize_plugin_errors
                c_handle = getattr(handle, func_name)
                if not c_handle:
                    raise RuntimeError(
                        f"No handle found for api({methods}): {path} from {handle.deployment_name}.{func_name}"
                    )
                framex_response.headers["X-Raw-Output"] = str(direct_output)
                if stream:

                    async def stream_with_error() -> AsyncIterable[Any]:
                        try:
                            if auth_keys is not None:
                                _verify_api_key(framex_request, framex_request.headers.get("Authorization"))
                            gen = adapter._stream_call(c_handle, **request_kwargs)
                            if not isinstance(gen, AsyncIterable) and inspect.isawaitable(gen):
                                gen = await gen
                            chunks = gen if isinstance(gen, AsyncIterable) else iterate_in_threadpool(iter(gen))
                            async for chunk in chunks:
                                yield chunk
                        except Exception as e:
                            logger.opt(exception=e, colors=True).error(
                                f"<r>Failed to stream api({methods}): {path} "
                                f"from {handle.deployment_name}.{func_name}</r>"
                            )
                            if isinstance(e, HTTPException):
                                error: dict[str, Any] = {"status": e.status_code, "message": e.detail}
                            elif normalize_plugin_errors:
                                error = dict(format_plugin_error(e))
                            else:
                                error = {"status": 500, "message": safe_error_message(e)}
                            yield make_stream_event(StreamEnventType.ERROR, error)

                    return StreamingResponse(  # type: ignore
                        stream_with_error(),
                        media_type="text/event-stream",
                    )

                if cache is None:
                    framex_response.headers[CACHE_STATUS_HEADER] = CacheStatus.BYPASS
                    return await adapter._acall(c_handle, **request_kwargs)  # type: ignore
                if not settings.cache.enabled:
                    framex_response.headers[CACHE_STATUS_HEADER] = CacheStatus.DISABLED
                    return await adapter._acall(c_handle, **request_kwargs)  # type: ignore

                return await request_cache.call(
                    request=framex_request,
                    response=framex_response,
                    path=path,
                    cache_config=cache,
                    request_kwargs=request_kwargs,
                    invoke=lambda: adapter._acall(c_handle, **request_kwargs),  # type: ignore
                )

            route_handler.__signature__ = inspect.Signature(  # type: ignore
                [
                    inspect.Parameter(
                        framex_request_param,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        annotation=Request,
                    ),
                    inspect.Parameter(
                        framex_response_param,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                        annotation=Response,
                    ),
                    *[
                        inspect.Parameter(
                            name,
                            inspect.Parameter.KEYWORD_ONLY,
                            annotation=tp,
                            default=inspect.Parameter.empty,
                        )
                        for name, tp in params
                    ],
                ]
            )

            # Inject auth dependency if needed
            dependencies = []
            if auth_keys is not None:
                logger.trace(f"API({path}) with tags {tags} requires auth.")
                dependencies.append(Depends(api_key_header if stream else _verify_api_key))

            self.add_api_route(
                path,
                route_handler,
                methods=methods,
                tags=tags,
                response_class=StreamingResponse if stream else JSONResponse,
                dependencies=dependencies,
                include_in_schema=include_in_schema,
                description=description,
                **kwargs,
            )
            methods_str = ",".join(m.upper() for m in methods)
            short_path = shorten_str(path)
            logger.opt(colors=True).success(
                f"API route registered: {methods_str:<4} <g>{short_path:<45}</g> ({handle.deployment_name})"
            )
            return True
        except Exception as e:
            logger.opt(exception=e, colors=True).error(
                f'<r>Failed to register api "{escape_tag(path)}" from {handle.deployment_name}</r>'
            )
        return False

    @staticmethod
    def _internal_param_name(
        base_name: str,
        params: list[tuple[str, type | Callable]],
        reserved: set[str] | None = None,
    ) -> str:
        unavailable = {name for name, _ in params}
        if reserved:
            unavailable.update(reserved)
        name = base_name
        while name in unavailable:
            name = f"{name}_"
        return name

    if settings.server.engine is Engine.RAY:
        # Serve needs a class-bound route to associate the app with this replica.
        @app.get("/ping")
        async def inner(self) -> str:  # pragma: no cover
            return "pong"

    def __repr__(self):
        return BACKEND_NAME

    def add_api_route(
        self,
        path: str,
        endpoint: Callable[..., Any],
        *,
        methods: list[str] | None = None,
        tags: list[str] | None = None,
        description: str | None = None,
        include_in_schema: bool = True,
        **kwargs: Any,
    ) -> None:
        method_set: set[str] = {m.upper() for m in methods} if methods else {"GET"}
        norm_path = re.sub(r"\{[^}]+\}", "{}", path)

        for route in app.routes:
            if (
                isinstance(route, APIRoute)
                and re.sub(r"\{[^}]+\}", "{}", route.path) == norm_path
                and (route.methods is None or route.methods & method_set)
            ):
                raise RuntimeError(f"Duplicate API route: {sorted(method_set)} {norm_path}")

        app.add_api_route(
            path,
            endpoint,
            methods=list(method_set),  # type: ignore
            tags=tags,  # type: ignore
            include_in_schema=include_in_schema,
            **kwargs,
        )

        if include_in_schema and tags:
            names = list({tag["name"] for tag in app.state.tags_metadata_map})
            for tag in tags:
                if tag not in names:
                    app.state.tags_metadata_map.append(
                        {
                            "name": tag,
                            "description": description,
                        },
                    )
