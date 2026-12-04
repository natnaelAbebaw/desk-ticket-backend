"""The agent loop: the model picks lookups one at a time, our code runs them.

    ticket -> model: {"tool": "get_payouts", "args": {}} -> run it -> result T1
           -> model: {"tool": "get_order", ...}          -> run it -> result T2
           -> model: {"tool": "finish"}                  -> done: [T1, T2]

This only gathers evidence. The reply is written afterwards by app/answers/draft.py,
from the help articles and these results together, and checked the same way. Keeping
the two apart means the model never writes the answer and decides on tools in one go,
and every number in the answer is checked against a result.

Like draft.py there is no database or HTTP here, so the API and the eval run the same
code. Limits, in the order they apply:

- max_calls lookups. A loop that keeps asking is stopped, and the draft is written from
  what it found so far.
- A repeated lookup does not run again; the model is told where the earlier result is.
- tool_timeout for each lookup. A slow system is an outage, not something to wait out.
- The caller's overall time limit (app/answers/service.py) covers everything.
"""

import asyncio
import json
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ValidationError

from app.agent.prompt import (
    build_messages,
    error_message,
    result_message,
    step_schema,
    step_text,
)
from app.agent.tools import FINISH, TOOLS
from app.answers.prompt import Source, tool_source
from app.live import AccountScope, LiveData, LiveDataError, NotFound
from app.llm import LLM, Done, Message, TextDelta

# Stored arguments are cut to this, in case a model writes a novel into one.
ARGS_MAX_CHARS = 500

UNAVAILABLE = (
    "The company's account system could not be reached, so this customer's live data "
    "is unknown right now."
)


class Stop(StrEnum):
    """Why the loop ended."""

    finished = "finished"  # the model said it had what it needed
    limit = "limit"  # it wanted more lookups than allowed
    invalid_step = "invalid_step"  # its reply was not a step; we go on without it
    unavailable = "unavailable"  # the account system is down


@dataclass(frozen=True)
class Planning:
    """The model is choosing the next step (it may think for a while)."""

    step: int


@dataclass(frozen=True)
class ToolCalled:
    step: int
    tool: str
    args: dict[str, Any]


@dataclass(frozen=True)
class ToolFinished:
    step: int
    tool: str
    # As stored (see _stored_args), so the saved answer and the eval record what was
    # asked for next to what came back, without matching it up with ToolCalled.
    args: dict[str, Any]
    # T1, T2, ...: set when the result became evidence the answer can cite. None when
    # nothing ran (bad arguments, a repeat), so there is nothing to cite.
    label: str | None
    ok: bool
    text: str
    duration_ms: int


@dataclass
class Gathered:
    """The last event, always."""

    stop: Stop
    steps: list[ToolFinished] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    prompt_tokens: int = 0
    output_tokens: int = 0


GatherEvent = Planning | ToolCalled | ToolFinished | Gathered


class _Step(BaseModel):
    tool: str
    args: dict[str, Any] = {}


async def gather(
    llm: LLM,
    live: LiveData,
    scope: AccountScope,
    ticket: str,
    *,
    max_calls: int,
    tool_timeout: float,
) -> AsyncGenerator[GatherEvent, None]:
    """Yields progress and each lookup as it happens, then one Gathered.

    Raises LLMError if the model fails (the caller decides what that means). A failing
    lookup never raises: it becomes a result the model and the answer can use.
    """
    result = Gathered(Stop.limit)
    messages = build_messages(ticket, max_calls=max_calls)
    schema = step_schema()
    # Lookup -> the label of its result, for the repeat guard.
    done: dict[str, str] = {}
    calls = 0
    # One more step than lookups: the last one is where the model says "finish".
    for number in range(1, max_calls + 2):
        yield Planning(number)
        text, truncated = await _complete(llm, messages, schema, result)
        step = None if truncated else _parse(text)
        if step is None:
            # Not worth a retry: the answer can still be written from the articles and
            # whatever was found so far, which is better than failing the whole draft.
            result.problems.append(f"step {number}: the reply was not a valid step")
            result.stop = Stop.invalid_step
            break
        if step.tool == FINISH:
            result.stop = Stop.finished
            break
        if calls == max_calls:
            result.stop = Stop.limit
            break
        calls += 1
        args = _stored_args(step.args)
        messages.append(Message("assistant", step_text(step.tool, args)))
        yield ToolCalled(number, step.tool, args)

        finished, reply, outage = await _run(
            live, scope, step, done, len(result.sources) + 1, number, tool_timeout
        )
        if finished.label is not None:
            result.sources.append(tool_source(int(finished.label[1:]), step.tool, finished.text))
        result.steps.append(finished)
        messages.append(reply)
        yield finished
        if outage:
            # Every other lookup would fail the same way.
            result.stop = Stop.unavailable
            break
    yield result


async def _run(
    live: LiveData,
    scope: AccountScope,
    step: _Step,
    done: dict[str, str],
    next_label: int,
    number: int,
    tool_timeout: float,
) -> tuple[ToolFinished, Message, bool]:
    """Run one requested lookup, if it may run. Returns the record, what to tell the
    model, and whether the account system is down."""
    started = time.monotonic()

    def finish(text: str, *, ok: bool, label: str | None) -> ToolFinished:
        ms = round((time.monotonic() - started) * 1000)
        return ToolFinished(number, step.tool, _stored_args(step.args), label, ok, text, ms)

    tool = TOOLS.get(step.tool)
    if tool is None:
        # The step schema makes this impossible with Ollama. Other providers, or a
        # schema that is not enforced, could still send it.
        text = f"There is no tool {step.tool!r}. Use one of: {', '.join(TOOLS)}."
        return finish(text, ok=False, label=None), error_message(step.tool, text), False
    try:
        args = tool.args.model_validate(step.args)
    except ValidationError as exc:
        problems = "; ".join(error["msg"] for error in exc.errors())
        text = f"The arguments for {tool.name} are not valid: {problems}."
        return finish(text, ok=False, label=None), error_message(tool.name, text), False

    key = json.dumps([tool.name, args.model_dump(mode="json")], sort_keys=True)
    if key in done:
        # Running it again would give the same answer and cost a step. Telling the
        # model where the result is usually breaks the loop.
        text = f"You already made this lookup. Its result is {done[key]}. Use it, or finish."
        return finish(text, ok=False, label=None), error_message(tool.name, text), False

    label = f"T{next_label}"
    ok, outage = False, False
    try:
        async with asyncio.timeout(tool_timeout):
            text = await tool.run(live, scope, args)
        ok = True
    except NotFound as exc:
        # Evidence too: "No order ORD-9 in this customer's account" is worth saying.
        text = str(exc)
    except (LiveDataError, TimeoutError):
        # Also evidence: the answer may then say the data could not be checked, rather
        # than guess it. Only our own timeout lands here; the caller's overall limit
        # arrives as a cancellation and passes through.
        text, outage = UNAVAILABLE, True
    done[key] = label
    return finish(text, ok=ok, label=label), result_message(label, tool.name, text), outage


async def _complete(
    llm: LLM, messages: list[Message], schema: dict[str, Any], result: Gathered
) -> tuple[str, bool]:
    """One whole step from the model. Steps are short and never shown, so unlike the
    answer there is nothing to gain from reading them while they stream."""
    pieces: list[str] = []
    truncated = False
    # aclosing: if this task is cancelled (the client left), the model stops now.
    async with aclosing(llm.stream(messages, schema=schema)) as stream:
        async for delta in stream:
            match delta:
                case TextDelta(text=piece):
                    pieces.append(piece)
                case Done():
                    truncated = delta.truncated
                    result.prompt_tokens += delta.prompt_tokens
                    result.output_tokens += delta.output_tokens
    return "".join(pieces), truncated


def _parse(text: str) -> _Step | None:
    start, end = text.find("{"), text.rfind("}")
    try:
        return _Step.model_validate_json(text[start : end + 1] if 0 <= start < end else text)
    except ValidationError:
        return None


def _stored_args(args: dict[str, Any]) -> dict[str, Any]:
    """The arguments as recorded and shown. Never used to run anything: the tool's own
    model validates the original."""
    if len(json.dumps(args)) <= ARGS_MAX_CHARS:
        return args
    return {"truncated": json.dumps(args)[:ARGS_MAX_CHARS]}
