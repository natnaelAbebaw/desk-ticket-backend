"""The answer eval: scoring, and one run over seeded data with a scripted LLM."""

import json

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.embeddings import FakeEmbedder
from app.evals.answers import AnswerResult, print_report, run_case, summarize
from app.evals.retrieval import EvalCase, EvalError
from app.ingestion import worker
from app.llm import FakeLLM, LLMError
from app.models.workspace import Workspace
from app.seed.__main__ import seed_workspace
from app.seed.data import WORKSPACES


def result(**changes: object) -> AnswerResult:
    values: dict[str, object] = {
        "id": "x",
        "type": "exact",
        "question": "q",
        "expect": ["A"],
        "retrieved": True,
        "status": "answered",
        "reason": None,
        "answer": "yes",
        "cited": ["A"],
        "attempts": 1,
        "problems": [],
        "seconds": 1.0,
        "output_tokens": 1,
    }
    return AnswerResult(**{**values, **changes})  # type: ignore[arg-type]


def test_summary_counts(capsys: pytest.CaptureFixture[str]) -> None:
    refused = {"status": "no_answer", "reason": "not_answerable", "answer": None, "cited": []}
    results = [
        result(),
        result(cited=["B"], retrieved=False),  # answered without the right chunk
        result(**refused),  # too careful: the chunk was there
        result(**refused, retrieved=False),  # right to refuse: search missed it
        result(expect=[], retrieved=False, cited=["B"], attempts=2, problems=["p"]),  # invented
        result(expect=[], retrieved=False, **refused),
        result(expect=[], retrieved=False, **{**refused, "reason": "no_sources"}, attempts=0),
    ]
    summary = summarize(results)
    assert (summary["answerable"], summary["answered"]) == (4, 2)
    assert summary["cited_expected"] == 1
    assert summary["refused_with_source"] == 1
    assert summary["answered_without_source"] == 1
    assert (summary["unanswerable"], summary["refused"]) == (3, 2)
    # The last one never reached the model, so it has no attempt to judge.
    assert (summary["passed_first_time"], summary["model_called"]) == (5, 6)
    print_report(results, summary)
    assert "ANSWERED BUT UNANSWERABLE: 1" in capsys.readouterr().out


async def test_run_case_on_seeded_data(
    db_engine: AsyncEngine,
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    embedder: FakeEmbedder,
) -> None:
    async with factory() as session:
        await seed_workspace(session, WORKSPACES[0])
        workspace_id = await session.scalar(
            select(Workspace.id).where(Workspace.slug == "kettle-demo")
        )
    while await worker.run_once(factory, settings, embedder):
        pass
    case = EvalCase(
        id="code", question="K-310", type="exact", expect=["Card readers > Error codes"]
    )
    reply = {
        "answerable": True,
        "citations": [{"source": "S1", "quote": "Firmware update failed"}],
        "answer": "The firmware update failed. [S1]",
    }
    llm = FakeLLM([json.dumps(reply)])
    scored = await run_case(factory, embedder, llm, workspace_id, case)
    assert scored.retrieved and scored.cited_expected

    with pytest.raises(EvalError, match="language model failed"):
        await run_case(factory, embedder, FakeLLM([LLMError("down")]), workspace_id, case)
