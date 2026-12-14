from typing import Any

import pytest

import framex
from framex.cli import framex as framex_cli
from framex.config import settings
from framex.consts import VERSION


def test_framex_version_option(runner):
    """framex --version prints version"""
    result = runner.invoke(framex_cli, ["--version"])
    assert result.exit_code == 0
    assert VERSION in result.output


def test_run_command_with_defaults(monkeypatch, runner):
    """
    framex run
    - should NOT override settings
    - should call framex.run()
    """
    called = {"called": False}

    def fake_run(*_: Any, **__: Any) -> None:
        called["called"] = True

    monkeypatch.setattr(framex, "run", fake_run)

    original_host = settings.server.host
    original_port = settings.server.port
    original_engine = settings.server.engine

    result = runner.invoke(framex_cli, ["run"])

    assert result.exit_code == 0
    assert called["called"] is True
    assert "🚀 Starting FrameX with configuration" in result.output

    assert settings.server.host == original_host
    assert settings.server.port == original_port
    assert settings.server.engine == original_engine


def test_run_command_override_basic_options(monkeypatch, runner) -> None:
    """
    framex run --host --port
    - should override settings
    """

    def fake_run(*args: Any, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr(framex, "run", fake_run)

    result = runner.invoke(
        framex_cli,
        [
            "run",
            "--host",
            "127.0.0.1",
            "--port",
            "9999",
        ],
    )

    assert result.exit_code == 0
    assert settings.server.host == "127.0.0.1"
    assert settings.server.port == 9999


@pytest.mark.parametrize("engine", ["single", "exec", "forkserver", "ray"])
def test_run_command_engine(monkeypatch, runner, engine):
    called = {}
    monkeypatch.setattr(framex, "run", lambda **kwargs: called.update(kwargs))
    result = runner.invoke(framex_cli, ["run", "--engine", engine])
    assert result.exit_code == 0
    assert called["engine"] == engine


@pytest.mark.parametrize("arguments", [["--use-ray"], ["--no-use-ray"], ["--engine", "invalid"]])
def test_run_rejects_unknown_engine_options(runner, arguments):
    result = runner.invoke(framex_cli, ["run", *arguments])
    assert result.exit_code == 2


def test_run_command_with_dashboard_options(monkeypatch, runner) -> None:
    """
    Test --dashboard-host and --dashboard-port options
    """

    def fake_run(*args, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr(framex, "run", fake_run)

    result = runner.invoke(
        framex_cli,
        [
            "run",
            "--dashboard-host",
            "0.0.0.0",  # noqa: S104
            "--dashboard-port",
            "8265",
        ],
    )

    assert result.exit_code == 0
    assert settings.server.dashboard_host == "0.0.0.0"  # noqa: S104
    assert settings.server.dashboard_port == 8265


def test_run_command_with_num_cpus(monkeypatch, runner) -> None:
    """
    Test --num-cpus option
    """

    def fake_run(*args: Any, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr(framex, "run", fake_run)

    result = runner.invoke(framex_cli, ["run", "--num-cpus", "4"])

    assert result.exit_code == 0
    assert settings.server.num_cpus == 4


def test_run_command_with_enable_proxy(monkeypatch, runner) -> None:
    """
    Test --enable-proxy / --no-enable-proxy options
    """

    def fake_run(*args: Any, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr(framex, "run", fake_run)

    # Test --enable-proxy
    result = runner.invoke(framex_cli, ["run", "--enable-proxy"])
    assert result.exit_code == 0
    assert settings.server.enable_proxy is True

    # Test --no-enable-proxy
    result = runner.invoke(framex_cli, ["run", "--no-enable-proxy"])
    assert result.exit_code == 0
    assert settings.server.enable_proxy is False


def test_run_command_with_load_plugins(monkeypatch, runner) -> None:
    called = {}
    monkeypatch.setattr(settings, "load_plugins", ["configured"])
    monkeypatch.setattr(settings, "load_builtin_plugins", ["echo"])
    monkeypatch.setattr(framex, "run", lambda **kwargs: called.update(kwargs))

    result = runner.invoke(
        framex_cli,
        [
            "run",
            "--load-plugins",
            "plugin1",
            "--load-plugins",
            "plugin2",
            "--load-builtin-plugins",
            "builtin1",
        ],
    )

    assert result.exit_code == 0
    assert called == {
        "engine": None,
        "load_plugins": ["configured", "plugin1", "plugin2"],
        "load_builtin_plugins": ["echo", "builtin1"],
    }
