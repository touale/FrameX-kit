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

Each path shows how `framex.run()` starts the same two plugins. In the two isolated engines, blue outlines mark where common libraries are loaded for the workers.

<a href="../img/framex-architecture.svg">
  <picture>
    <source media="(max-width: 620px)" srcset="../img/framex-architecture.svg#compact">
    <img src="../img/framex-architecture.svg" width="1080" alt="Single runs both plugins in one process. Exec starts two workers that import libraries separately. Forkserver preloads libraries once before forking both workers. Ray Serve manages deployment replicas.">
  </picture>
</a>

For **N running plugins** (N ≥ 1), FrameX starts the following processes, excluding any subprocesses the plugins create themselves.

| Engine                    | Who starts the plugins                           | Processes managed by the engine  |
| ------------------------- | ------------------------------------------------ | -------------------------------- |
| [single](#single-process) | The host constructs all plugins in memory        | 1 host                           |
| [exec](#exec)             | The host starts one fresh interpreter per plugin | 1 host + N workers               |
| [forkserver](#forkserver) | A Linux preloader forks one worker per plugin    | 1 host + 1 preloader + N workers |
| [ray](#ray-serve)         | Ray Serve starts replicas of each deployment     | Varies by deployment             |

Choose one engine per interpreter. The default is `single`. Set `server.engine` in TOML, `SERVER__ENGINE` in the environment, `framex run --engine single` on the command line or `framex.run(engine="single")` in Python. An explicit argument overrides configuration. Restart the process to switch engines.

For all local engines, pass plugin lists to `framex.run()`. Avoid importing plugin modules manually or preloading them via `framex.load_plugins()` and `framex.load_builtin_plugins()`.

### Single Process

FastAPI and all plugins share one Python process and event loop. `LocalAdapter.bind()` creates each instance and `APIIngress` stores it in `app.state.deployments_dict`. When Plugin A calls an API declared in [`required_remote_apis`](./cross_plugin_access.md), the adapter looks up Plugin B by deployment name and calls its method directly.

FrameX constructs the deployments, registers their routes, then awaits each `on_start()` before accepting requests. The built-in proxy starts first when enabled. Other plugins start in plugin ID order, with each plugin's deployments in registration order. A startup hook can call dependencies that have already initialized.

Preflight and import failures appear in `/docs` and other plugins can still load. Unresolved required dependencies, constructor exceptions and startup hook exceptions fail startup. There is no startup deadline in this engine. A plugin that blocks or retries forever can prevent the entire service from starting.

### Exec

For each plugin module, `PluginSupervisor` starts a fresh interpreter with `python -m framex.driver._worker` and sends configuration through stdin. Each worker has its own Python module cache and reports its routes to the host. Choose `exec` for portability or when a dependency needs a fresh interpreter or custom Python startup hooks.

### Forkserver

On Linux, the host starts one single-threaded preloader. It imports asyncio, FastAPI, Pydantic, HTTPX and Uvicorn, then forks one worker per plugin. Each child starts its own process group, receives configuration from the host over a socket pair and imports FrameX and its plugin. The host forwards requests directly to the workers. The preloader stays outside the request path.

The preloader skips Python startup hooks and loads dependencies from the environment's site-packages directories. Both isolated engines run plugin imports and startup hooks inside the individual workers.

#### What the workers share

Consider a page of Python heap memory allocated while importing a common library. **P** is the preloader. **A** and **B** are workers. Each arrow maps a process to a physical page.

[![Exec allocates a page per worker. After fork, P, A and B share a page. When B writes, it receives a private copy while P and A continue sharing the original.](../img/framex-worker-memory.svg)](../img/framex-worker-memory.svg)

In `exec`, each interpreter builds its own Python objects. In `forkserver`, the workers initially share unchanged pages with the preloader through [Linux copy-on-write](https://man7.org/linux/man-pages/man2/fork.2.html). When B writes to a shared page, the kernel gives B a private copy. A and the preloader keep the original.

The memory benefit depends on how many pages stay shared. Compare total [proportional set size (PSS)](https://man7.org/linux/man-pages/man5/proc_pid_smaps.5.html) across the host, all workers and the preloader under the same workload. Summing resident set sizes counts shared pages more than once.

### Ray Serve

The driver loads plugins, binds the ingress and plugin deployments, and submits the application with `serve.run()`. [Ray Serve](https://docs.ray.io/en/latest/serve/architecture.html) manages the replicas of each deployment.

The Ray Serve HTTP proxy sends requests to the FastAPI ingress. `RayAdapter` calls the target deployment through a Serve handle. Plugin A can also call Plugin B through a handle obtained by deployment name. See [Integrating Ray Engine](../advanced_usage/ray_engine.md) for installation and configuration.

## Isolated Local Plugins

Both `exec` and `forkserver` keep the host available during plugin startup. The following settings and readiness rules apply to these two engines.

```toml
load_builtin_plugins = ["echo"]
load_plugins = ["your_project.plugins.foo", "your_project.plugins.bar"]

[server]
engine = "exec"
plugin_startup_timeout = 60
```

Built-in and external plugins each get a worker. Deployments from the same plugin share that process. Initialize GPU runtimes and database clients inside the worker. Process isolation provides no CPU, memory or GPU quotas.

The host handles authentication, public routing and documentation. It forwards each request to the ready worker that owns the route. The worker validates the parameters and invokes the plugin through `LocalAdapter`. The proxy worker discovers upstream routes during startup and reports them to the host when ready. Private HTTP traffic uses authenticated loopback listeners on ephemeral ports.

### Worker Startup and Readiness

For a statically declared HTTP route, `POST /manifest` tells the supervisor which worker owns the path. The worker then constructs its deployments and awaits their `on_start()` hooks concurrently. After `POST /ready`, the supervisor probes the worker's private `/health` endpoint before forwarding traffic.

[![Both isolated engines return 404 until the host learns a route, then 503 while its worker starts. A successful private health probe lets the host mark the worker ready.](../img/framex-worker-startup.svg)](../img/framex-worker-startup.svg)

The host serves `/health` while plugins start. Refresh `/docs` and expand **Plugins** to see their state.

| State                  | What to expect                                                                                                                            |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| DISCOVERED or STARTING | Paths are unknown until the plugin reports them. An unknown path returns 404. A registered path returns 503 until the worker is ready.    |
| READY                  | All deployments completed `on_start()` and the worker answered a readiness probe.                                                         |
| FAILED                 | Import, construction or initialization failed, or the worker exited. Check server logs for the failing stage.                             |
| TIMEOUT                | Startup exceeded the positive timeout in seconds. FrameX requests termination and allows three seconds before forcing the worker to stop. |

The deadline includes import, construction and all startup hooks. Return from `on_start()` once the plugin can serve requests. Keep long-lived background tasks separate. FrameX makes one startup attempt per worker. After fixing the failure, restart the service to try again.

### Calls Between Workers

On the first call to Plugin B, Plugin A's worker sends `POST /resolve` to the supervisor. The supervisor checks the declared dependency and the target's readiness, then returns the target worker's address and a short-lived credential scoped to that path. The caller caches this result and sends `POST /invoke` directly to Plugin B's worker. Proxy mappings and registered proxy functions still go through the supervisor.

Use JSON-compatible arguments and results. The target plugin constructs its own request models. A call to an unavailable dependency fails immediately, so avoid depending on startup order. Named `FUNC` dependencies can only resolve within the same plugin process. A cross-process `FUNC` dependency fails the calling plugin's initialization.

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
