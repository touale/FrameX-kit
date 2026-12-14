"""Local proxy calls keep registered Python functions in their owning process."""

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import validate_call

from framex.consts import PROXY_FUNC_HTTP_PATH
from framex.utils import cache_encode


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
        function = validate_call(func_callable)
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
