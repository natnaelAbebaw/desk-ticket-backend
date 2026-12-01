from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any, Literal, Protocol


class LLMError(Exception):
    """The model could not produce a reply (down, timed out, model missing, bad reply).

    Messages should say what to do, because they end up in logs an admin reads. They are
    not sent to API clients, which get a fixed message instead.
    """


@dataclass(frozen=True)
class Message:
    role: Literal["system", "user", "assistant"]
    content: str


# What a streaming reply is made of. Three small classes rather than one with optional
# fields, so `match` in the caller handles each kind explicitly.


@dataclass(frozen=True)
class ThinkingDelta:
    """A piece of the model's private reasoning. Never shown or stored: it is unchecked,
    often wrong on the way to a right answer, and may quote sources at length. It is
    surfaced only so callers know the model is busy rather than stuck."""

    text: str


@dataclass(frozen=True)
class TextDelta:
    """A piece of the actual reply."""

    text: str


@dataclass(frozen=True)
class Done:
    """The last item of every complete reply."""

    # True when the reply hit the output limit, so it is cut off mid-sentence.
    truncated: bool
    prompt_tokens: int
    # Includes thinking tokens: they cost time and money like any other.
    output_tokens: int


Delta = ThinkingDelta | TextDelta | Done


class LLM(Protocol):
    """What the app needs from a language model. See Embedder for why it is a Protocol."""

    # Stored on each answer, so results can be compared per model.
    model: str

    def stream(
        self, messages: list[Message], *, schema: dict[str, Any]
    ) -> AsyncGenerator[Delta, None]:
        """Reply piece by piece, as JSON matching the schema.

        Providers constrain generation to the schema when they can, but callers must
        still validate: the reply can be cut off, or the constraint may not hold.
        """
        ...

    async def aclose(self) -> None:
        """Release connections. Called once when the process shuts down."""
        ...
