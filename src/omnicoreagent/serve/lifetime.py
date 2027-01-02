"""How a server's process ends: in good order when it is told to, and by itself
when it has stopped answering.
"""

from __future__ import annotations

import asyncio
import faulthandler
import sys
from typing import Any

from omnicoreagent.core.logging import logger


def create_server(config: Any, app: Any) -> Any:
    """A uvicorn server that says when it begins to stop.

    uvicorn waits for open connections before it tells the application anything,
    so a stream that follows a session, which ends only when its client leaves,
    waited for the application and the application for it."""
    import uvicorn

    class Server(uvicorn.Server):
        async def shutdown(self, sockets: Any = None) -> None:
            app.state.stopping.set()
            await super().shutdown(sockets=sockets)

    return Server(config)


class Watchdog:
    """Ends the process when its event loop has stood still for too long.

    A process that hangs does not exit, so nothing starts it again: Docker reports
    it as unhealthy and leaves it. A tool that blocks the loop (``time.sleep`` in an
    ``async def``, a client that waits for ever) did that to the whole server. Ended,
    it is started again, and its runs go on as after any crash.

    The timer is ``faulthandler``'s: a thread in C, which needs neither the loop nor
    the interpreter's lock, and which writes where every thread stood. That is how
    one finds the tool.
    """

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self.seconds <= 0 or self._task is not None:
            return
        self._wind()
        self._task = asyncio.create_task(self._tick(), name="omniserve-watchdog")
        logger.info(f"OmniServe: a loop that stands still for {self.seconds:g}s ends the process")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None
        faulthandler.cancel_dump_traceback_later()

    def _wind(self) -> None:
        # The real stderr: a test runner's stand-in has no file behind it.
        faulthandler.dump_traceback_later(self.seconds, exit=True, file=sys.__stderr__)

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(self.seconds / 4)
            self._wind()
