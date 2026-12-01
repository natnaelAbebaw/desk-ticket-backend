"""A scripted LLM for tests. It replies with exactly what it was told to."""

from collections.abc import AsyncGenerator
from typing import Any

from app.llm.base import Delta, Done, LLMError, Message, TextDelta, ThinkingDelta


class FakeLLM:
    def __init__(self, replies: list[str | LLMError] | None = None, *, model: str = "fake-llm"):
        self.model = model
        # One per call, in order. An LLMError is raised instead of returned.
        self.replies = list(replies or [])
        # Every prompt received, so tests can check what was (and was not) sent.
        self.calls: list[list[Message]] = []
        # Set to True when the caller stopped reading before the end.
        self.stopped_early = False

    async def stream(
        self, messages: list[Message], *, schema: dict[str, Any]
    ) -> AsyncGenerator[Delta, None]:
        self.calls.append(list(messages))
        reply = self.replies.pop(0) if self.replies else '{"answerable": false}'
        if isinstance(reply, LLMError):
            raise reply
        complete = False
        try:
            yield ThinkingDelta("Let me look at the sources.")
            # Split every 7 characters, so words, escapes, and JSON keys get cut in
            # awkward places the way a real model's tokens cut them.
            for start in range(0, len(reply), 7):
                yield TextDelta(reply[start : start + 7])
            complete = True
            yield Done(truncated=False, prompt_tokens=100, output_tokens=len(reply) // 4)
        finally:
            self.stopped_early = not complete

    async def aclose(self) -> None:
        return None
