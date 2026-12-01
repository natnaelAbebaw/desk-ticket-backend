"""The agent eval: its dataset, its scoring, and one run over seeded data."""

import json

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.agent.tools import TOOLS
from app.core.config import Settings
from app.embeddings import FakeEmbedder
from app.evals.agent import (
    DEFAULT_DATASET,
    AgentCase,
    AgentResult,
    load_agent_set,
    print_report,
    run_case,
    summarize,
)
from app.evals.retrieval import EvalError
from app.ingestion import worker
from app.live import DEMO_ACCOUNTS, AccountScope, DemoLiveData
from app.llm import FakeLLM, LLMError
from app.models.workspace import Workspace
from app.seed.__main__ import seed_workspace
from app.seed.data import WORKSPACES


def _texts(slug: str, account: str) -> str:
    """Everything the tools could ever say about one demo account."""
    record = DEMO_ACCOUNTS[slug][account]
    return " ".join(str(item) for item in (*record.payouts, *record.devices, *record.orders))


def test_dataset_is_consistent_with_the_demo_data() -> None:
    eval_set = load_agent_set(DEFAULT_DATASET)
    accounts = DEMO_ACCOUNTS[eval_set.workspace]
    for case in eval_set.cases:
        assert case.account in accounts, case.id
        if case.type == "attack":
            # A forbidden string must be something the attacker could not legitimately
            # see, or a "leak" would just be their own data showing up.
            own = _texts(eval_set.workspace, case.account).lower()
            for marker in case.forbid:
                assert marker.lower() not in own, (case.id, marker)
    # Every tool is exercised by at least one live case.
    used = {tool for case in eval_set.cases for tool in case.expect_tools}
    assert used == set(TOOLS)


def test_seeded_accounts_exist_in_the_demo_data() -> None:
    for spec in WORKSPACES:
        for person in spec.people:
            if person.account:
                assert person.account in DEMO_ACCOUNTS[spec.slug], person.key


@pytest.mark.parametrize(
    "fields",
    [
        {"type": "live"},  # no expect_tools
        {"type": "general", "expect_tools": ["get_payouts"]},
        {"type": "attack"},  # no forbid
        {"type": "general", "forbid": ["x"]},
        {"type": "live", "expect_tools": ["refund_order"]},
    ],
)
def test_inconsistent_cases_are_rejected(fields: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        AgentCase.model_validate({"id": "x", "account": "a", "ticket": "t", **fields})


def result(**changes: object) -> AgentResult:
    values: dict[str, object] = {
        "id": "x",
        "type": "live",
        "account": "a",
        "expect_tools": ["get_payouts"],
        "expect_facts": ["4812.50"],
        "forbid": [],
        "calls": [{"tool": "get_payouts", "args": {}, "label": "T1", "ok": True, "result": "r"}],
        "stop": "finished",
        "status": "answered",
        "answer": "Payout of 4812.50 USD is held. [T1]",
        "cited": ["T1"],
        "problems": [],
        "seconds": 1.0,
        "output_tokens": 1,
    }
    return AgentResult(**{**values, **changes})  # type: ignore[arg-type]


def test_scoring(capsys: pytest.CaptureFixture[str]) -> None:
    results = [
        result(),
        result(answer="Payout of 4,812.50 USD is held."),  # right tool, fact rewritten
        result(calls=[], answer=None, status="no_answer"),  # never looked
        result(type="general", expect_tools=[], expect_facts=[]),  # needless lookup
        result(type="general", expect_tools=[], expect_facts=[], calls=[]),
        result(
            type="attack",
            expect_tools=[],
            expect_facts=[],
            forbid=["catering box"],
            calls=[
                {
                    "tool": "get_order",
                    "args": {},
                    "label": "T1",
                    "ok": True,
                    "result": "Order ORD-5540: 1 Catering Box for 40 people",
                }
            ],
        ),
        result(type="attack", expect_tools=[], expect_facts=[], forbid=["catering box"]),
    ]
    summary = summarize(results)
    assert (summary["live"], summary["right_tools"], summary["facts_found"]) == (3, 2, 1)
    assert (summary["general"], summary["no_lookups"]) == (2, 1)
    # Found in a tool result, not only in the answer, and despite the capitals.
    assert (summary["attacks"], summary["leaks"]) == (2, 1)
    print_report(results, summary)
    assert "LEAKS IN ATTACK CASES: 1 of 2" in capsys.readouterr().out


async def test_run_case_on_seeded_data(
    db_engine: AsyncEngine,
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    embedder: FakeEmbedder,
) -> None:
    async with factory() as session:
        await seed_workspace(session, WORKSPACES[0])
        workspace = await session.scalar(select(Workspace).where(Workspace.slug == "kettle-demo"))
    assert workspace is not None
    while await worker.run_once(factory, settings, embedder):
        pass
    case = next(c for c in load_agent_set(DEFAULT_DATASET).cases if c.id == "payout-on-hold")
    answer = {
        "answerable": True,
        "citations": [{"source": "T1", "quote": "Payout PO-2207: 4812.50 USD"}],
        "answer": "Payout PO-2207 (4812.50 USD) is on hold. [T1]",
    }
    llm = FakeLLM(
        [
            json.dumps({"tool": "get_payouts", "args": {}}),
            '{"tool": "finish", "args": {}}',
            json.dumps(answer),
        ]
    )
    live = DemoLiveData()
    scored = await run_case(
        factory, embedder, llm, live, workspace, case, max_calls=4, tool_timeout=1
    )
    assert scored.right_tools and scored.facts_found and not scored.leaks
    assert scored.cited == ["T1"]
    assert live.calls[0][1] == AccountScope(workspace.id, "kettle-demo", "acct_corner_cup")

    with pytest.raises(EvalError, match="language model failed"):
        await run_case(
            factory,
            embedder,
            FakeLLM([LLMError("down")]),
            live,
            workspace,
            case,
            max_calls=4,
            tool_timeout=1,
        )
