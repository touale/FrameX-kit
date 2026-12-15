"""One clean Linux preloader per supervisor. Run by filename to avoid importing FrameX."""

import asyncio
import gc
import json
import os
import signal
import site
import socket
import sys
from collections.abc import AsyncGenerator
from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class ForkedWorker:
    pid: int
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    returncode: int | None = None

    @classmethod
    async def start(cls, channel: socket.socket, config: dict[str, Any]) -> "ForkedWorker":
        # Wait for setsid() before transferring this worker's configuration.
        reader, writer = await asyncio.open_connection(sock=channel)
        try:
            pid = int(await reader.readline())
            writer.write(json.dumps((sys.path, sys.prefix, sys.exec_prefix, config)).encode())
            writer.write_eof()
            return cls(pid, reader, writer)
        except BaseException:
            writer.close()
            raise

    def kill(self) -> None:
        os.killpg(self.pid, signal.SIGKILL)

    async def wait(self) -> int:
        if self.returncode is None:
            # The preloader reaps this child and sends its exit code on the same socket.
            try:
                status = await self.reader.readline()
            except ConnectionError:
                status = b""
            if not status:
                # The preloader died. No other process will reap and report this worker.
                with suppress(ProcessLookupError):
                    self.kill()
            self.returncode = int(status) if status else -signal.SIGKILL
            self.writer.close()
        return self.returncode


@asynccontextmanager
async def fork_workers(count: int) -> AsyncGenerator[list[socket.socket], None]:
    with ExitStack() as hosts, ExitStack() as children:
        channels, fds = [], []
        for _ in range(count):
            host, child = socket.socketpair()
            channels.append(hosts.enter_context(host))
            fds.append(children.enter_context(child).fileno())
        server = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            __file__,
            json.dumps(site.getsitepackages()),
            *map(str, fds),
            stdin=asyncio.subprocess.DEVNULL,
            pass_fds=fds,
            start_new_session=True,
        )
        children.close()
        try:
            yield channels
        finally:
            # Close channels for any workers cancelled before their PID handshake.
            hosts.close()
            try:
                await asyncio.wait_for(server.wait(), timeout=3)
            except (TimeoutError, asyncio.CancelledError):
                with suppress(ProcessLookupError):
                    server.kill()
                await server.wait()


def _serve() -> None:
    # -I -S excludes the project, PYTHONPATH, .pth files and sitecustomize.
    sys.path.extend(json.loads(sys.argv[1]))
    for module in ("fastapi", "pydantic", "httpx", "uvicorn"):
        __import__(module)
    if "framex" in sys.modules or len(list(Path("/proc/self/task").iterdir())) != 1:
        raise RuntimeError("Preloading requires a clean single-threaded interpreter")
    gc.collect()
    gc.freeze()

    channels = [socket.socket(fileno=int(fd)) for fd in sys.argv[2:]]
    children = {}
    for channel in channels:
        pid = os.fork()
        if pid == 0:
            os.setsid()
            for other in channels:
                if other is not channel:
                    other.close()
            # No worker receives credentials until it has its own process group
            # and has closed every other worker's channel.
            data = b""
            with channel, channel.makefile("rb") as stream, suppress(ConnectionError):
                channel.sendall(f"{os.getpid()}\n".encode())
                data = stream.read()
            if not data:
                # The host stopped or timed out before this child was ready.
                return
            sys.path[:], sys.prefix, sys.exec_prefix, config = json.loads(data)
            del data
            sys.argv[:] = ["framex.driver._worker"]
            os.environ["PYTHONPATH"] = os.pathsep.join(sys.path)
            from framex.driver._worker import run

            run(config)
            return
        children[pid] = channel

    while children:
        pid, status = os.wait()
        with children.pop(pid) as channel, suppress(ConnectionError):
            channel.sendall(f"{os.waitstatus_to_exitcode(status)}\n".encode())


if __name__ == "__main__":
    _serve()
