# Plugin Loading & Startup

This chapter explains how FrameX loads plugins and starts the runtime.

## Loading Methods

FrameX supports two loading methods:

1. load plugins in Python code
1. declare plugins in configuration

In both cases, startup ends with `framex.run()`.

## Load Plugins in Python Code

Pass both plugin lists to `framex.run()`. FrameX selects the execution backend before loading plugins.

```python
import framex


def main() -> None:
    framex.run(load_builtin_plugins=["echo"], load_plugins=["your_project.plugins.foo"])


if __name__ == "__main__":
    main()
```

### Multiple Plugins

```python
import framex


def main() -> None:
    framex.run(
        load_builtin_plugins=["echo", "proxy"],
        load_plugins=["your_project.plugins.foo", "your_project.plugins.bar"],
    )
```

### Package Path

You can also load a package path:

```python
framex.run(load_plugins=["your_project.plugins"])
```

Use a module path when you want one plugin:

- `your_project.plugins.foo`

Use a package path when you want FrameX to search under that package:

- `your_project.plugins`

Every loaded plugin module or package must define:

```python
__plugin_meta__ = PluginMetadata(...)
```

## Load Plugins from Configuration

You can declare the startup plugin list in `config.toml`:

```toml
load_builtin_plugins = ["echo", "proxy"]
load_plugins = [
  "your_project.plugins.foo",
  "your_project.plugins.bar",
]
```

Then start FrameX normally:

```python
import framex

framex.run()
```

This is useful when different environments need different plugin sets without changing code.

## Load Plugins from CLI

The CLI exposes the same loading model.

```bash
framex run --load-builtin-plugins echo --load-plugins your_project.plugins.foo
```

Both options are repeatable:

```bash
framex run \
  --load-builtin-plugins echo \
  --load-builtin-plugins proxy \
  --load-plugins your_project.plugins.foo \
  --load-plugins your_project.plugins.bar
```

CLI options append to the configured plugin lists. In Python, a list passed explicitly to `framex.run()` replaces the corresponding list from settings.

## Execution Engines

Choose one engine per interpreter. The default is `single`. Use `server.engine` in TOML, `SERVER__ENGINE` in the environment, `framex run --engine single` on the command line or `framex.run(engine="single")` in Python. An explicit argument overrides configuration. Restart the process to switch engines.

For all local engines, pass plugin lists to `framex.run()`. Avoid importing plugin modules manually or preloading them via `framex.load_plugins()` and `framex.load_builtin_plugins()`. The `ray` engine uses the [Ray Serve deployment lifecycle](../advanced_usage/ray_engine.md).

### Single Process

With `engine = "single"`, the plugins and FastAPI run in the same interpreter. FrameX constructs the deployments, registers their routes, then awaits each `on_start()` before accepting requests. The built-in proxy starts first. Other plugins start in plugin ID order, with each plugin's deployments in registration order. Declare remote APIs as usual. A startup hook can call dependencies that have already initialized.

Preflight and import failures appear in `/docs` and other plugins can still load. Unresolved required dependencies, constructor exceptions and startup hook exceptions fail startup. There is no startup deadline in this engine. A plugin that blocks or retries forever can prevent the entire service from starting.

## Isolated Local Plugins

Choose `exec` or `forkserver` when the host must stay available during plugin startup.

```toml
load_builtin_plugins = ["echo"]
load_plugins = ["your_project.plugins.foo", "your_project.plugins.bar"]

[server]
engine = "exec"
plugin_startup_timeout = 60
```

FrameX discovers modules in the host and runs each plugin in its own process. Deployments from the same plugin share that process. The host handles authentication, public routing and documentation. The proxy worker discovers upstream routes during startup and reports them to the host when ready. Private HTTP traffic uses authenticated loopback listeners on ephemeral ports. Process isolation provides no CPU, memory or GPU quotas.

| Engine       | Behavior                                                                                                                                                                                                                                            |
| ------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `exec`       | Starts a fresh Python interpreter per plugin. Use this for portability, for environments with custom Python startup hooks, or when a dependency requires a fresh interpreter.                                                                       |
| `forkserver` | Linux local mode only. A separate single-threaded interpreter preloads asyncio, FastAPI, Pydantic, HTTPX and Uvicorn. It forks a worker for each plugin, allowing them to share memory pages. The public server never forks its running event loop. |

The preloader skips Python startup hooks and loads dependencies from the environment's site-packages directories. Each child gets its own process group, loads FrameX, checks the plugin source, imports it and runs its startup hooks. Initialize GPU runtimes and database clients inside the plugin worker. The extra process has a fixed memory cost. Compare total proportional set size (PSS) for your workload before enabling it.

The host serves `/health` while plugins start. Refresh `/docs` and expand **Plugins** to see their state.

| State                  | What to expect                                                                                                                            |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| DISCOVERED or STARTING | Paths are unknown until the plugin reports them. An unknown path returns 404. A registered path returns 503 until the worker is ready.    |
| READY                  | All deployments completed `on_start()` and the worker answered a readiness probe.                                                         |
| FAILED                 | Import, construction or initialization failed, or the worker exited. Check server logs for the failing stage.                             |
| TIMEOUT                | Startup exceeded the positive timeout in seconds. FrameX requests termination and allows three seconds before forcing the worker to stop. |

The deadline includes import, construction and all startup hooks. Return from `on_start()` once the plugin can serve requests. Keep long-lived background tasks separate. FrameX makes one startup attempt per worker. After fixing the failure, restart the service to try again.

Use `required_remote_apis` and `_call_remote_api("/api/v1/...", ...)` for calls between plugins. Use JSON-compatible arguments and results. The target plugin constructs its own request models. A call to an unavailable dependency fails immediately, so avoid depending on startup order. Named FUNC dependencies can only resolve within the same plugin process. A cross-process FUNC dependency fails the calling plugin's initialization.

## Source Preflight

FrameX automatically checks external algorithm plugins before importing them. Package plugins are checked as a whole, including unused submodules. Single-file plugins are checked together with statically resolvable local imports and parent package initializers. Plugin discovery does not import packages to locate their children.

Algorithm plugins expose interfaces through `@on_request(...)`; they do not assemble the host Web application. Preflight rejects access to `framex.driver.ingress` or `framex.driver.application`, application lifecycle and middleware changes, route and exception-handler modifications, and creation of FastAPI or Starlette applications. Import aliases and direct assignment aliases are checked too. Normal request, response, upload, Pydantic, and `CacheContext` types remain available.

Use explicit imports. Wildcard imports, dynamic code execution, unresolved dynamic import targets, unreadable source, and plugin entrypoints without Python source are rejected. Framework-owned built-in plugins are identified by their source location rather than a third-party module name.

A rejected plugin executes no entrypoint or parent initializer through the FrameX loader, registers no interfaces or deployments, and is not retried during that startup. Other independent plugins continue loading. Logs and the docs plugin status show the source location and rejection reason. Source snapshots are used for admitted modules instead of cached bytecode; restart after changing plugin source. Installed packages are retained for diagnosis.

Preflight is a static contract check, not a security sandbox. It cannot prove arbitrary Python code safe or inspect every behavior of third-party dependencies. Untrusted code still requires execution isolation.

## Rule of Thumb

Use this simple rule:

- one plugin module: `your_project.plugins.foo`
- multiple plugin modules: pass a list to `framex.run(load_plugins=[...])`
- one plugin package tree: `your_project.plugins`
- built-in plugin: `framex.run(load_builtin_plugins=["echo"])`

Keep plugin paths explicit and stable. That makes startup behavior easier to understand and debug.
