"""Which implementation of the agent loop runs: our own, or the LangGraph one.

Both take the same inputs and yield the same events (see loop.gather), so callers
pick one by name and never import either module directly. AGENT_ENGINE sets it for
the app, and `make eval-agent ENGINE=langgraph` for the eval.
"""

from collections.abc import AsyncGenerator, Callable
from typing import Literal

from app.agent import graph, loop
from app.agent.loop import GatherEvent
from app.agent.prompt import AGENT_VERSION
from app.live import AccountScope, LiveData
from app.llm import LLM

Engine = Literal["loop", "langgraph"]

Gather = Callable[..., AsyncGenerator[GatherEvent, None]]

ENGINES: dict[str, Gather] = {"loop": loop.gather, "langgraph": graph.gather}


def gather(
    engine: Engine,
    llm: LLM,
    live: LiveData,
    scope: AccountScope,
    ticket: str,
    *,
    max_calls: int,
    tool_timeout: float,
) -> AsyncGenerator[GatherEvent, None]:
    return ENGINES[engine](llm, live, scope, ticket, max_calls=max_calls, tool_timeout=tool_timeout)


def agent_version(engine: Engine) -> str:
    """Stored on each answer. The engine is part of it, because two engines with the
    same prompt can still behave differently (see the note on pausing in graph.py).
    The original loop keeps the bare version, so earlier answers compare directly."""
    return AGENT_VERSION if engine == "loop" else f"{AGENT_VERSION}+{engine}"
