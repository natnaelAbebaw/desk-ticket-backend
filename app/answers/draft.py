"""One question and its sources in, one checked answer (or "I don't know") out.

No database and no HTTP here, so the API (service.py) and the eval run the same code.
"""

from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import TypeAdapter, ValidationError

from app.answers.checks import Citation, check_citations, check_reply
from app.answers.extract import AnswerExtractor
from app.answers.prompt import REPLY_SCHEMA, Source, build_messages, retry_message
from app.llm import LLM, Done, Message, TextDelta, ThinkingDelta
from app.models.answer import AnswerStatus, NoAnswerReason

# The first try and one retry. A model that fails twice with its mistakes pointed out
# rarely succeeds the third time, and every try costs a full generation.
MAX_ATTEMPTS = 2

_CITATIONS = TypeAdapter(list[Citation])


class Stage(StrEnum):
    thinking = "thinking"
    writing = "writing"


@dataclass(frozen=True)
class Progress:
    stage: Stage
    attempt: int


@dataclass(frozen=True)
class Token:
    """Answer text to show. Its citations have already passed the checks."""

    text: str


@dataclass(frozen=True)
class Reset:
    """Discard the text shown so far: the finished reply failed a check."""


@dataclass
class Outcome:
    """The last event, always."""

    status: AnswerStatus
    reason: NoAnswerReason | None = None
    answer: str | None = None
    citations: list[Citation] = field(default_factory=list)
    attempts: int = 0
    # Why each failed attempt was rejected, for debugging and the eval.
    problems: list[str] = field(default_factory=list)
    prompt_tokens: int = 0
    output_tokens: int = 0


DraftEvent = Progress | Token | Reset | Outcome


async def draft(
    llm: LLM, question: str, sources: Sequence[Source]
) -> AsyncGenerator[DraftEvent, None]:
    """Yields progress and answer text as they come, then one Outcome.

    Raises LLMError if the model fails. Anything else the model does wrong ends in an
    Outcome: a retry, then "I don't know".
    """
    if not sources:
        # Nothing to answer from, so there is nothing to ask the model.
        yield Outcome(AnswerStatus.no_answer, NoAnswerReason.no_sources)
        return

    outcome = Outcome(AnswerStatus.no_answer, NoAnswerReason.failed_checks)
    messages = build_messages(question, sources)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        outcome.attempts = attempt
        extractor = AnswerExtractor()
        stage: Stage | None = None
        may_stream: bool | None = None  # None until the answer starts
        streamed = False
        truncated = False
        problems: list[str] = []

        # aclosing: leaving the loop early must close the model's stream right away,
        # which stops the model. Left to the garbage collector it could run on for minutes.
        async with aclosing(llm.stream(messages, schema=REPLY_SCHEMA)) as stream:
            async for delta in stream:
                match delta:
                    case ThinkingDelta():
                        if stage is None:
                            stage = Stage.thinking
                            yield Progress(stage, attempt)
                    case TextDelta(text=piece):
                        if stage is not Stage.writing:
                            stage = Stage.writing
                            yield Progress(stage, attempt)
                        new_text = extractor.feed(piece)
                        if may_stream is None and extractor.started:
                            may_stream, problems = _gate(extractor, sources)
                            if problems:
                                break  # no point finishing a reply we will reject
                        if may_stream and new_text:
                            streamed = True
                            yield Token(new_text)
                    case Done():
                        truncated = delta.truncated
                        outcome.prompt_tokens += delta.prompt_tokens
                        outcome.output_tokens += delta.output_tokens

        if not problems:
            checked = check_reply(extractor.text, sources, truncated=truncated)
            if checked.reply is not None:
                if not checked.reply.answerable:
                    outcome.reason = NoAnswerReason.not_answerable
                else:
                    outcome.status, outcome.reason = AnswerStatus.answered, None
                    outcome.answer = checked.reply.answer.strip()
                    outcome.citations = checked.reply.citations
                    if not streamed:
                        # The citations came after the answer, so the text was held back
                        # until now.
                        yield Token(outcome.answer)
                yield outcome
                return
            problems = checked.problems

        outcome.problems += [f"attempt {attempt}: {problem}" for problem in problems]
        if streamed:
            yield Reset()
        messages = [
            *messages,
            Message("assistant", extractor.text),
            retry_message(problems),
        ]
    yield outcome


def _gate(extractor: AnswerExtractor, sources: Sequence[Source]) -> tuple[bool, list[str]]:
    """The answer is about to start: may it be shown as it is written?

    Yes only if the citations are already here and all pass. If they are not here (the
    model used another order), the answer is held until the full check at the end. If
    they are here and wrong, returns the problems, so the attempt can stop now.
    """
    prefix = extractor.prefix()
    if prefix is None or prefix.get("answerable") is not True or "citations" not in prefix:
        return False, []
    try:
        citations = _CITATIONS.validate_python(prefix["citations"])
    except ValidationError:
        return False, ["the citations were not in the required shape"]
    problems = check_citations(citations, sources)
    return not problems, problems
