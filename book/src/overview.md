# Overview

<p align="center">
  <img src="./img/framex-logo.svg" alt="FrameX logo" width="120" height="120">
</p>

**FrameX** lets teams build Python plugins independently and expose them through one FastAPI service. Clients use the same HTTP endpoints whether the plugins run in one process, in isolated workers or on Ray Serve.

## Service Architecture

![FrameX service architecture. Dashed arrows show plugin setup. Solid arrows show client requests, calls between plugins, and proxy requests to upstream APIs.](./img/framex-service-architecture.svg)

Each request goes to the plugin that owns the matching route. Plugin A declares a dependency on Plugin B and [calls its API](./basic_usage/cross_plugin_access.md) through FrameX. The optional [proxy plugin](./advanced_usage/system_proxy_plugin.md) forwards selected requests to upstream services.

See [Execution Engines](./basic_usage/plugin_loading_&_startup.md#execution-engines) for how each engine starts and runs the plugins.

## What Problem It Solves

FrameX is most useful when multiple teams need to ship capabilities in parallel, call each other through stable service interfaces, and keep implementation details private so each team can work without understanding or depending on other teams' codebases.

Use it when you need to:

- build service capabilities as plug-and-play modules
- let multiple engineers or teams ship in parallel with clearer ownership boundaries
- split a growing service into independently evolving capability units
- call other teams' capabilities without depending on their codebases
- expose local plugins and upstream APIs behind one consistent service surface
- integrate third-party or internal HTTP services with minimal client-side changes
- start with simple local execution and scale to Ray when needed
- keep the system extensible as capabilities, teams, and traffic grow

## Why FrameX Instead Of Plain FastAPI

Plain FastAPI is a good choice for a single cohesive application. FrameX is better when the real problem is not route handling, but service decomposition, team boundaries, and cross-service integration.

Compared with plain FastAPI, FrameX gives you:

- plugin boundaries for clearer ownership between capabilities and teams
- a better development model for plug-and-play modules and parallel delivery
- one consistent surface for local capabilities and upstream HTTP services
- internal callable APIs in addition to normal HTTP routes
- explicit dependency declarations between capabilities
- the ability to start locally and move to Ray-backed execution without rewriting plugin code

If you only need a small application with a stable route surface and one codebase, plain FastAPI is usually simpler.
