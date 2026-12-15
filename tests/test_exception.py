import pytest

import framex
from framex.plugin.model import PluginApi


def test_run_rejects_ray_in_test_mode():
    with pytest.raises(RuntimeError, match="test_mode does not support engine='ray'"):
        framex.run(engine="ray", test_mode=True)


async def test_call_not_exist_plugin() -> None:
    from framex.plugin import call_plugin_api

    with pytest.raises(expected_exception=RuntimeError) as excinfo:
        await call_plugin_api(api_name="/call_not_exist_plugin")
    assert "not found" in str(excinfo.value)

    with pytest.raises(expected_exception=RuntimeError) as excinfo:
        await call_plugin_api(api_name="func.call_not_exist_plugin")
    assert "API func.call_not_exist_plugin is not found" in str(excinfo.value)

    with pytest.raises(expected_exception=RuntimeError) as excinfo:
        await call_plugin_api(api_name=PluginApi(api="/call_not_exist_plugin", deployment_name="deployment_name"))
    assert "No handle or function found for deployment(deployment_name:__call__)" in str(excinfo.value)
