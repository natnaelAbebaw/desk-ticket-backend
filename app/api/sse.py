"""Server-sent events: a plain HTTP response that stays open and sends text blocks like

    event: token
    data: {"text": "Yes, "}

Browsers and Postman understand them natively. One-way is all we need (the question is
already in the request), so this is simpler than WebSockets.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from fastapi.responses import StreamingResponse

# Proxies close connections that stay silent, and a CPU model can read its prompt for a
# minute before the first word. A line starting with ":" is a comment clients ignore.
HEARTBEAT_SECONDS = 15.0

Send = Callable[[str, Any], Awaitable[None]]


def sse_response(work: Callable[[Send], Awaitable[None]]) -> StreamingResponse:
    """Run `work(send)` and stream whatever it sends."""
    return StreamingResponse(
        _stream(work),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            # nginx would otherwise collect the whole response before passing it on.
            "X-Accel-Buffering": "no",
        },
    )


_tasks: set[asyncio.Task[None]] = set()


def _finished(task: asyncio.Task[None]) -> None:
    _tasks.discard(task)
    if not task.cancelled():
        task.exception()  # mark it as seen; _stream raises it if anyone is listening


async def _stream(work: Callable[[Send], Awaitable[None]]) -> AsyncIterator[str]:
    queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def send(event: str, data: Any) -> None:
        # json.dumps escapes line breaks, which would otherwise end the event early.
        queue.put_nowait(f"event: {event}\ndata: {json.dumps(data)}\n\n")

    async def run() -> None:
        try:
            await work(send)
        finally:
            queue.put_nowait(None)  # tells the loop below that nothing more is coming

    # The work runs in its own task, so this loop is free to send heartbeats meanwhile.
    task = asyncio.create_task(run())
    # The event loop itself keeps only weak references to tasks, and this one can outlive
    # the generator while it cleans up.
    _tasks.add(task)
    task.add_done_callback(_finished)
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if item is None:
                break
            yield item
        await task  # raise here if the work failed, so the server logs it
    finally:
        # Reached early when the client disconnects: Starlette then cancels this
        # generator. Cancelling the work stops the model too.
        #
        # Exactly one cancel may reach the work. Starlette (through anyio) keeps
        # cancelling this generator until it exits, and gather() or a plain `await task`
        # would pass every one of those on, interrupting the work while it closes its
        # connection to the model. The model would then run on for nobody. wait() does
        # not pass cancellation on, so the work finishes its cleanup in its own time.
        task.cancel()
        await asyncio.wait({task})
