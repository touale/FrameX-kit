"""Local proxy calls keep registered Python functions in their owning process."""

import inspect
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any

from pydantic import PydanticSchemaGenerationError, TypeAdapter, validate_call

from framex.consts import PROXY_FUNC_HTTP_PATH
from framex.utils import cache_encode


def _validate_callback(callback: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    try:
        return validate_call(callback)
    except PydanticSchemaGenerationError:
        # @on_proxy wraps the plugin's callable. An injection decorator may
        # expose the original signature while supplying a session locally.
        target = getattr(callback, "__wrapped__", callback)
        declared = inspect.signature(target, follow_wrapped=False).parameters
        signature = inspect.signature(callback, eval_str=True)
        injected = set()
        for name, param in signature.parameters.items():
            if (
                name in declared
                or param.annotation is inspect.Parameter.empty
                or not inspect.isclass(param.annotation)
            ):
                continue
            try:
                TypeAdapter(param.annotation)
            except PydanticSchemaGenerationError:
                injected.add(name)
        if not injected:
            raise

    @wraps(callback)
    async def call(**kwargs: Any) -> Any:
        # A **kwargs parameter must not let callers override injected resources.
        if injected.intersection(kwargs):
            raise TypeError("Cannot supply process-local proxy arguments")
        return await callback(**kwargs)

    call.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=[p for p in signature.parameters.values() if p.name not in injected]
    )
    return validate_call(call)


class ProxyHandle:
    def __init__(
        self,
        dispatch: Callable[[str, dict[str, Any]], Awaitable[Any]],
        register: Callable[[str], Awaitable[None]],
    ):
        self.dispatch = dispatch
        self.register = register
        self.functions: dict[str, Callable[..., Awaitable[Any]]] = {}

    async def register_proxy_function(self, func_name: str, func_callable: Callable[..., Awaitable[Any]]) -> bool:
        if func_name in self.functions:
            return False
        function = _validate_callback(func_callable)
        await self.register(func_name)
        self.functions[func_name] = function
        return True

    async def invoke_registered(self, name: str, arguments: dict[str, Any]) -> str:
        if name not in self.functions:
            raise RuntimeError("Proxy function not registered")
        return cache_encode(await self.functions[name](**arguments))

    async def call_proxy_function(self, func_name: str, data: str) -> Any:
        return await self.dispatch(PROXY_FUNC_HTTP_PATH, {"func_name": func_name, "data": data})

    async def check_is_gen_api(self, path: str) -> bool:  # noqa: ARG002
        # The worker collects streaming results for internal calls.
        return False

    async def __call__(self, proxy_path: str, **kwargs: Any) -> Any:
        return await self.dispatch(proxy_path, kwargs)
