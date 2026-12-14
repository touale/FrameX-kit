from collections.abc import Callable, Collection

from framex.config import Engine, settings
from framex.consts import PROXY_PLUGIN_NAME
from framex.log import logger
from framex.plugin.manage import PluginManager
from framex.plugin.model import ApiType, Plugin, PluginApi
from framex.plugin.on import _PROXY_REGISTRY

from . import _manager, call_plugin_api, get_loaded_plugins


def load_plugins(*plugin_dir: str) -> set[Plugin]:
    if settings.server.engine is not Engine.RAY:
        raise RuntimeError("Local plugins must be loaded by framex.run(load_plugins=...)")
    return _manager.load_plugins(plugin_dir)


def _builtin_modules(names: Collection[str]) -> dict[str, str]:
    if any(not name.isidentifier() for name in names):
        raise ValueError("Expected built-in plugin names")
    return {name: f"framex.plugins.{name}" for name in names}


def load_builtin_plugins(*names: str) -> set[Plugin]:
    if settings.server.engine is not Engine.RAY:
        raise RuntimeError("Local plugins must be loaded by framex.run(load_builtin_plugins=...)")
    return _manager.load_plugins(_builtin_modules(names).values())


def _validate_proxy(names: set[str], enable_proxy: bool) -> None:
    if enable_proxy and "proxy" not in names:
        raise RuntimeError("enable_proxy requires 'proxy' in load_builtin_plugins")


def discover_local_plugins(builtin_plugins: list[str], plugins: list[str], enable_proxy: bool) -> dict[str, str]:
    if get_loaded_plugins():
        raise RuntimeError("Cannot isolate preloaded plugins. Pass plugin lists to framex.run()")
    modules = _builtin_modules(builtin_plugins)
    _validate_proxy(set(modules), enable_proxy)
    for name, module in PluginManager.discover_modules(plugins).items():
        if name in modules and modules[name] != module:
            logger.error("Skipping external plugin {} with duplicate plugin ID {}", module, name)
            continue
        modules[name] = module
    return modules


@logger.catch(reraise=True)
def auto_load_plugins(builtin_plugins: list[str], plugins: list[str], enable_proxy: bool = False) -> set[Plugin]:
    loaded_builtin_plugins = {
        plugin.name for plugin in get_loaded_plugins() if plugin.module_name.startswith("framex.plugins.")
    }
    candidate_builtin_plugins = set(builtin_plugins) - loaded_builtin_plugins
    _validate_proxy(loaded_builtin_plugins | candidate_builtin_plugins, enable_proxy)

    loaded = (
        _manager.load_plugins(_builtin_modules(candidate_builtin_plugins).values())
        if candidate_builtin_plugins
        else set()
    )
    if plugins:
        loaded.update(_manager.load_plugins(plugins))
    return loaded


async def register_proxy_func(func: Callable) -> None:
    if not settings.server.enable_proxy:  # pragma: no cover
        logger.warning(f"Proxy is not enabled, skip registering proxy function({func.__name__}).")
        return
    full_func_name = f"{func.__module__}.{func.__name__}"
    if full_func_name not in _PROXY_REGISTRY:  # pragma: no cover
        raise RuntimeError(f"Function {full_func_name} is not registered as a proxy function.")

    api_reg = PluginApi(
        deployment_name=PROXY_PLUGIN_NAME,
        call_type=ApiType.PROXY,
        func_name="register_proxy_function",
    )
    await call_plugin_api(
        api_reg,
        func_name=full_func_name,
        func_callable=_PROXY_REGISTRY[full_func_name],
    )
