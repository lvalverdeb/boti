"""An agent owning tool sessions (MCP client sessions, browser drivers).

Use case: *AI agents and tooling* in ``docs/LIFECYCLE_USE_CASES.md``.
Feature shown: the async hook runs in the task that called ``aclose()``, so
an ``AsyncExitStack`` entered by that task can be exited there, in reverse
order, exactly as an ``async with`` block would. Built on ``boti.core.Agent``.
A tiny async context manager stands in for an MCP ``ClientSession``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from types import TracebackType
from typing import Self

from boti.core.agent import Agent


class ToolSession:
    def __init__(self, name: str, log: list[str]) -> None:
        self.name, self._log = name, log

    async def __aenter__(self) -> Self:
        await asyncio.sleep(0)
        self._log.append(f"open {self.name}")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await asyncio.sleep(0)
        self._log.append(f"close {self.name}")

    async def call(self, tool: str) -> str:
        return f"{self.name}.{tool}()"


class ToolAgent(Agent):
    def __init__(self, **config: object) -> None:
        self._stack = contextlib.AsyncExitStack()
        self._sessions_open = False
        self.sessions: dict[str, ToolSession] = {}
        self.log: list[str] = []
        super().__init__(**config)

    async def open(self, *names: str) -> None:
        self._assert_open()
        for name in names:
            self.sessions[name] = await self._stack.enter_async_context(ToolSession(name, self.log))
        self._sessions_open = True

    async def _acleanup(self) -> None:
        await self._stack.aclose()  # exits every session, last opened first
        self._sessions_open = False

    def _cleanup(self) -> None:
        if self._sessions_open:
            raise RuntimeError(
                "tool sessions are still open: close the agent with 'await aclose()'"
            )


async def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("boti.core.lifecycle").setLevel(logging.CRITICAL)  # expected hook error
    async with ToolAgent(skip_logger=True) as agent:
        await agent.open("filesystem", "browser")
        print(await agent.sessions["browser"].call("navigate"))
    print("session log:", agent.log)
    assert agent.log == ["open filesystem", "open browser", "close browser", "close filesystem"]

    sync_closed = ToolAgent(skip_logger=True)
    await sync_closed.open("search")
    try:
        with sync_closed:
            pass
    except RuntimeError as exc:
        print(f"sync 'with' block: {exc}")
    await sync_closed._stack.aclose()  # tidy up what the guard could only report


if __name__ == "__main__":
    asyncio.run(main())
