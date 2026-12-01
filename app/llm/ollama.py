"""Replies from an open-source model on a local Ollama server.

Nothing leaves the machine: ticket text and company documents go only to our own
Ollama. The embedder (app/embeddings/ollama.py) uses the same server.
"""

import json
from collections.abc import AsyncGenerator
from typing import Any

import httpx

from app.llm.base import Delta, Done, LLMError, Message, TextDelta, ThinkingDelta

_ERROR_BODY_CHARS = 500


class OllamaLLM:
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        think: bool | None,
        context_tokens: int,
        max_output_tokens: int,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.model = model
        self._think = think
        self._options = {
            # Ollama's default context window is small, and a longer prompt is silently
            # cut from the start: the rules and first sources would vanish without an
            # error. Set it explicitly, big enough for prompt + thinking + answer.
            "num_ctx": context_tokens,
            # A hard stop, so a model that loops cannot generate forever.
            "num_predict": max_output_tokens,
            # Always pick the likeliest token. Support answers should be repeatable, and
            # an eval that gives different numbers every run is hard to learn from.
            "temperature": 0,
            "seed": 0,
        }
        # The read timeout is the longest silence allowed between two pieces of the
        # reply. On a CPU the first piece can take a minute (the model reads the whole
        # prompt first). The caller limits the total time (see app/answers/service.py).
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_seconds, connect=10),
            transport=transport,
        )

    async def stream(
        self, messages: list[Message], *, schema: dict[str, Any]
    ) -> AsyncGenerator[Delta, None]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "stream": True,
            # Structured output: Ollama only lets the model pick tokens that keep the
            # reply valid against this JSON schema.
            "format": schema,
            "options": self._options,
        }
        if self._think is not None:
            # Left out entirely for models that cannot think: Ollama rejects the field.
            body["think"] = self._think
        finished = False
        try:
            # Leaving this block early (an exception, or the caller closing the
            # generator) closes the connection, and Ollama then stops generating. So a
            # user who closes the page does not leave the model working for nobody.
            async with self._client.stream("POST", "/api/chat", json=body) as response:
                if response.status_code != 200:
                    raise await self._http_error(response)
                # Newline-delimited JSON: one small object per piece.
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    for delta in _parse(line):
                        yield delta
                        finished = finished or isinstance(delta, Done)
        except httpx.TimeoutException as exc:
            raise LLMError(f"Ollama did not answer in time ({exc!r})") from exc
        except httpx.HTTPError as exc:
            raise LLMError(
                f"Cannot reach Ollama at {self._client.base_url} ({exc!r}). "
                "Is it running? Start it with `make ollama`."
            ) from exc
        if not finished:
            # The connection ended without the final "done" object, for example because
            # Ollama was restarted. A partial reply must not pass for a whole one.
            raise LLMError("Ollama's reply ended early")

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _http_error(self, response: httpx.Response) -> LLMError:
        # A streaming response's body is not loaded yet.
        text = (await response.aread()).decode(errors="replace")[:_ERROR_BODY_CHARS]
        if response.status_code == 404:
            return LLMError(
                f"Ollama does not have model {self.model!r}. "
                f"Download it with `ollama pull {self.model}`."
            )
        return LLMError(f"Ollama returned {response.status_code}: {text}")


def _parse(line: str) -> list[Delta]:
    try:
        data = json.loads(line)
        if "error" in data:
            # Errors after streaming has started arrive as an object inside a 200 reply.
            raise LLMError(f"Ollama failed while replying: {data['error']}")
        message = data.get("message") or {}
        deltas: list[Delta] = []
        if message.get("thinking"):
            deltas.append(ThinkingDelta(message["thinking"]))
        if message.get("content"):
            deltas.append(TextDelta(message["content"]))
        if data.get("done"):
            deltas.append(
                Done(
                    truncated=data.get("done_reason") == "length",
                    prompt_tokens=int(data.get("prompt_eval_count") or 0),
                    output_tokens=int(data.get("eval_count") or 0),
                )
            )
        return deltas
    except (ValueError, AttributeError, TypeError) as exc:
        raise LLMError(f"Ollama sent an unreadable reply: {line[:_ERROR_BODY_CHARS]}") from exc
