r"""The same agent loop as app/agent/loop.py, built as a LangGraph graph.

This is a comparison exercise: what does a framework take off our hands, and what
does it hide? To keep the comparison fair, everything that is not orchestration is
shared with loop.py: the tools, the prompt and step schema, the argument checks, the
repeat guard, the timeout, and the events. Only the control flow moved.

    START -> plan --(stop set)--> END
              ^  \--(a lookup)--> act --(stop set)--> END
              |                    |
              +--------------------+

- `plan` asks the model for one step and decides: stop, or hand a lookup to `act`.
- `act` runs that lookup (through loop._run, so the same guards apply) and goes back.

How the pieces of loop.py map onto LangGraph:

- Local variables (messages, calls, done, ...) become the graph's State. Nodes never
  change it in place; they return the fields to update, and the graph merges them.
  Fields with a reducer (operator.add) are appended to, the others are replaced.
- The `for` loop and its `break`s become edges: a conditional edge after each node
  routes to END once `stop` is set.
- `yield`ing progress becomes the stream writer: nodes write events, and
  `astream(stream_mode="custom")` hands them to us in order.
- What a run needs but is not state (the model, the account system, the scope, the
  limits) goes in the run's `context`, so the graph is compiled once at import.

One difference to know about: a generator pauses at each `yield` until the caller
asks for more, but a graph node keeps running after it writes an event. Stopping a
run is still prompt (closing the stream cancels the running node and the model call
with it), but by then the node may already have started the next model request.
"""

import operator
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from app.agent.loop import (
    Gathered,
    GatherEvent,
    Planning,
    Stop,
    ToolCalled,
    ToolFinished,
    _complete,
    _parse,
    _run,
    _Step,
    _stored_args,
)
from app.agent.prompt import build_messages, step_schema, step_text
from app.agent.tools import FINISH
from app.answers.prompt import Source, tool_source
from app.live import AccountScope, LiveData
from app.llm import LLM, Message


class State(TypedDict):
    # Appended to: each node returns only the new items.
    messages: Annotated[list[Message], operator.add]
    steps: Annotated[list[ToolFinished], operator.add]
    sources: Annotated[list[Source], operator.add]
    problems: Annotated[list[str], operator.add]
    prompt_tokens: Annotated[int, operator.add]
    output_tokens: Annotated[int, operator.add]
    # Replaced: each node returns the whole new value.
    number: int  # model steps so far (1-based once `plan` has run)
    calls: int  # lookups run so far, counted against max_calls
    done: dict[str, str]  # lookup -> label of its result, for the repeat guard
    pending: _Step | None  # the lookup `plan` chose, for `act` to run
    stop: Stop | None  # set once the run should end; routes to END


@dataclass(frozen=True)
class Deps:
    """The run's inputs that are not state. Read by nodes through runtime.context."""

    llm: LLM
    live: LiveData
    scope: AccountScope
    max_calls: int
    tool_timeout: float


async def _plan(state: State, runtime: Runtime[Deps]) -> dict[str, Any]:
    deps = runtime.context
    number = state["number"] + 1
    runtime.stream_writer(Planning(number))
    # _complete adds the token counts to a Gathered; a throwaway one collects them here,
    # and the graph's reducers add them to the state.
    tally = Gathered(Stop.limit)
    text, truncated = await _complete(deps.llm, state["messages"], step_schema(), tally)
    update: dict[str, Any] = {
        "number": number,
        "pending": None,
        "prompt_tokens": tally.prompt_tokens,
        "output_tokens": tally.output_tokens,
    }
    step = None if truncated else _parse(text)
    if step is None:
        problem = f"step {number}: the reply was not a valid step"
        return {**update, "stop": Stop.invalid_step, "problems": [problem]}
    if step.tool == FINISH:
        return {**update, "stop": Stop.finished}
    if state["calls"] == deps.max_calls:
        return {**update, "stop": Stop.limit}
    return {**update, "pending": step}


async def _act(state: State, runtime: Runtime[Deps]) -> dict[str, Any]:
    deps = runtime.context
    step, number = state["pending"], state["number"]
    assert step is not None  # the edge after `plan` only comes here with a lookup
    args = _stored_args(step.args)
    runtime.stream_writer(ToolCalled(number, step.tool, args))
    # _run records the lookup in `done`. A copy, because state is never changed in
    # place: the graph applies the returned update instead.
    done = dict(state["done"])
    finished, reply, outage = await _run(
        deps.live, deps.scope, step, done, len(state["sources"]) + 1, number, deps.tool_timeout
    )
    runtime.stream_writer(finished)
    update: dict[str, Any] = {
        "calls": state["calls"] + 1,
        "done": done,
        "pending": None,
        "steps": [finished],
        "messages": [Message("assistant", step_text(step.tool, args)), reply],
    }
    if finished.label is not None:
        update["sources"] = [tool_source(int(finished.label[1:]), step.tool, finished.text)]
    if outage:
        # Every other lookup would fail the same way.
        update["stop"] = Stop.unavailable
    return update


def _next(after: str) -> Any:
    """The conditional edge out of a node: END once a stop reason is set."""

    def route(state: State) -> str:
        return END if state["stop"] is not None else after

    return route


def _build() -> Any:
    graph = StateGraph(State, context_schema=Deps)
    graph.add_node("plan", _plan)
    graph.add_node("act", _act)
    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", _next("act"), ["act", END])
    graph.add_conditional_edges("act", _next("plan"), ["plan", END])
    return graph.compile()


# Compiled once: compiling checks the graph's shape, and the per-run inputs come in
# through `context`, not through the graph.
GRAPH = _build()


async def gather(
    llm: LLM,
    live: LiveData,
    scope: AccountScope,
    ticket: str,
    *,
    max_calls: int,
    tool_timeout: float,
) -> AsyncGenerator[GatherEvent, None]:
    """The same contract as loop.gather: progress and lookups as they happen, then
    one Gathered. Raises LLMError if the model fails."""
    initial: State = {
        "messages": build_messages(ticket, max_calls=max_calls),
        "steps": [],
        "sources": [],
        "problems": [],
        "prompt_tokens": 0,
        "output_tokens": 0,
        "number": 0,
        "calls": 0,
        "done": {},
        "pending": None,
        "stop": None,
    }
    # LangGraph's own cap on node runs. Our limits end the run first (at most
    # max_calls + 1 plans and max_calls acts); this is a backstop against a routing bug,
    # which would otherwise loop for as long as the model kept answering.
    config = {"recursion_limit": 2 * max_calls + 3}
    final: dict[str, Any] | None = None
    stream = GRAPH.astream(
        initial,
        config=config,
        context=Deps(llm, live, scope, max_calls, tool_timeout),
        # "custom": what nodes write (our events). "values": the whole state after each
        # step, of which we keep the last.
        stream_mode=["custom", "values"],
    )
    # aclosing, as in loop.py's callers: closing this generator cancels the running
    # node, and with it the model call or lookup in flight.
    async with aclosing(stream) as chunks:
        async for mode, chunk in chunks:
            if mode == "custom":
                yield chunk
            else:
                final = chunk
    assert final is not None and final["stop"] is not None  # END is only reached so
    yield Gathered(
        stop=final["stop"],
        steps=final["steps"],
        sources=final["sources"],
        problems=final["problems"],
        prompt_tokens=final["prompt_tokens"],
        output_tokens=final["output_tokens"],
    )
