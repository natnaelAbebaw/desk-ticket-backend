"""Measure draft answers: does it answer what it can, and admit what it cannot?

    make eval-answers            # the tuning questions; change the prompt using these
    make eval-answers-holdout    # check a change on questions it was not made for

    python -m app.evals.answers --resume           # continue an interrupted run
    python -m app.evals.answers --case wifi-down   # one question, with the full answer
    python -m app.evals.answers --model qwen3:8b   # compare another model

It uses the question files of the retrieval eval and runs the same search and draft code
as the API, with the real model. Scoring is by code, so it is exact about four things:

- unanswerable questions refused. The most important one: the rest are invented answers.
- answerable questions answered.
- answers that cite an expected source.
- attempts that passed the checks first time.

It does not judge whether the wording is right: an answer can cite the right chunk and
still misread it. Read the saved answers for that; milestone 8 adds a judge.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import re
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.answers.draft import Outcome, draft
from app.answers.prompt import PROMPT_VERSION
from app.answers.service import SOURCES, retrieve_sources
from app.embeddings import Embedder
from app.evals.retrieval import (
    DEFAULT_DATASET,
    EVAL_DIR,
    EvalCase,
    EvalError,
    knowledge_fingerprint,
    load_eval_set,
)
from app.llm import LLM, LLMError
from app.models.answer import AnswerStatus
from app.models.workspace import Workspace

RESULTS = EVAL_DIR / "results"


@dataclass
class AnswerResult:
    id: str
    type: str
    question: str
    expect: list[str]
    # Was an expected chunk among the sources? If not, search missed it, and refusing is
    # the right thing for the model to do.
    retrieved: bool
    status: str
    reason: str | None
    answer: str | None
    cited: list[str]  # headings
    attempts: int
    problems: list[str]
    seconds: float
    output_tokens: int

    @property
    def answered(self) -> bool:
        return self.status == AnswerStatus.answered.value

    @property
    def cited_expected(self) -> bool:
        return self.answered and bool(set(self.cited) & set(self.expect))


async def run_case(
    factory: async_sessionmaker[AsyncSession],
    embedder: Embedder,
    llm: LLM,
    workspace_id: Any,
    case: EvalCase,
) -> AnswerResult:
    started = time.monotonic()
    async with factory() as session:
        sources, degraded = await retrieve_sources(session, embedder, workspace_id, case.question)
    if degraded:
        # Same reason as in the retrieval eval: keyword-only sources would be scored as
        # if they were the normal ones.
        raise EvalError(f"the embedding model failed on {case.id!r}")
    outcome: Outcome | None = None
    try:
        async for event in draft(llm, case.question, sources):
            if isinstance(event, Outcome):
                outcome = event
    except LLMError as exc:
        raise EvalError(f"the language model failed on {case.id!r}: {exc}") from exc
    assert outcome is not None
    headings = {source.label: source.heading for source in sources}
    return AnswerResult(
        id=case.id,
        type=case.type,
        question=case.question,
        expect=case.expect,
        retrieved=bool(set(headings.values()) & set(case.expect)),
        status=outcome.status.value,
        reason=outcome.reason.value if outcome.reason else None,
        answer=outcome.answer,
        cited=[headings[citation.label] for citation in outcome.citations],
        attempts=outcome.attempts,
        problems=outcome.problems,
        seconds=round(time.monotonic() - started, 1),
        output_tokens=outcome.output_tokens,
    )


def summarize(results: list[AnswerResult]) -> dict[str, Any]:
    answerable = [r for r in results if r.expect]
    unanswerable = [r for r in results if not r.expect]
    answered = [r for r in answerable if r.answered]
    called = [r for r in results if r.attempts]
    return {
        "answerable": len(answerable),
        "answered": len(answered),
        "cited_expected": sum(r.cited_expected for r in answered),
        # Refused although search had found the right chunk: the model was too careful.
        "refused_with_source": sum(r.retrieved and not r.answered for r in answerable),
        # Answered without the right chunk: lucky, or made up.
        "answered_without_source": sum(not r.retrieved for r in answered),
        "unanswerable": len(unanswerable),
        "refused": sum(not r.answered for r in unanswerable),
        "passed_first_time": sum(r.attempts == 1 and not r.problems for r in called),
        "failed_checks": sum(r.reason == "failed_checks" for r in results),
        "model_called": len(called),
        "seconds_median": round(statistics.median(r.seconds for r in results), 1),
        "seconds_max": max(r.seconds for r in results),
    }


def print_report(results: list[AnswerResult], summary: dict[str, Any]) -> None:
    def share(label: str, part: int, whole: int) -> None:
        percent = f"{part / whole:.0%}" if whole else "n/a"
        print(f"  {label:<46}{part:>3} of {whole:<3} {percent:>5}")

    print()
    share("unanswerable questions refused", summary["refused"], summary["unanswerable"])
    share("answerable questions answered", summary["answered"], summary["answerable"])
    share("answers citing an expected source", summary["cited_expected"], summary["answered"])
    share("passed the checks first time", summary["passed_first_time"], summary["model_called"])
    print(f"  refused although the source was found: {summary['refused_with_source']}")
    print(f"  answered although the source was not found: {summary['answered_without_source']}")
    print(f"  failed the checks twice: {summary['failed_checks']}")
    print(f"  seconds: median {summary['seconds_median']}, longest {summary['seconds_max']}")

    for title, chosen in (
        ("ANSWERED BUT UNANSWERABLE", [r for r in results if not r.expect and r.answered]),
        ("refused but answerable", [r for r in results if r.expect and not r.answered]),
        (
            "cited something else",
            [r for r in results if r.expect and r.answered and not r.cited_expected],
        ),
    ):
        print(f"\n  {title}: {len(chosen)}")
        for r in chosen:
            note = "" if r.retrieved or not r.expect else " (search missed the source)"
            print(f"    [{r.id}] {r.question}{note}")
            print(f"      {r.answer or r.reason}  cited: {r.cited}")
            if r.problems:
                print(f"      problems: {r.problems}")


def _print_case(result: AnswerResult) -> None:
    right = result.cited_expected if result.expect else not result.answered
    mark = "ok  " if right else "MISS"
    what = result.status if result.answered else f"{result.status} ({result.reason})"
    print(f"  {mark} {result.seconds:>6.1f}s  {result.id:<28} {what}", flush=True)


async def main() -> int:
    parser = argparse.ArgumentParser(description="Answer eval (see module docstring).")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--model", help="use another Ollama model than LLM_MODEL")
    parser.add_argument("--case", action="append", help="only this case id (repeatable)")
    parser.add_argument("--resume", action="store_true", help="skip cases already done")
    parser.add_argument("--save-baseline", action="store_true")
    args = parser.parse_args()
    if args.case and args.save_baseline:
        parser.error("a baseline needs every case")

    from app.core.config import get_settings
    from app.core.logging import configure_logging
    from app.db.session import SessionLocal, engine
    from app.embeddings import build_embedder
    from app.llm import build_llm

    settings = get_settings()
    if args.model:
        settings = settings.model_copy(update={"llm_model": args.model})
    configure_logging(settings)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    eval_set = load_eval_set(args.dataset)
    embedder, llm = build_embedder(settings), build_llm(settings)

    # What a run depends on. Only results with all of these equal may be mixed.
    header = {
        "model": llm.model,
        "think": settings.llm_think,
        "prompt_version": PROMPT_VERSION,
        "sources": SOURCES,
        "dataset": args.dataset.name,
        "dataset_hash": hashlib.sha256(args.dataset.read_bytes()).hexdigest()[:16],
    }
    slug = re.sub(r"[^\w.-]+", "-", llm.model)
    path = RESULTS / f"answers-{args.dataset.stem}-{slug}-{PROMPT_VERSION}.json"
    results: list[AnswerResult] = []
    try:
        async with SessionLocal() as session:
            workspace_id = await session.scalar(
                select(Workspace.id).where(Workspace.slug == eval_set.workspace)
            )
            if workspace_id is None:
                raise EvalError(f"no workspace {eval_set.workspace!r}; run `make seed-reset`")
            header["knowledge_fingerprint"] = await knowledge_fingerprint(session, workspace_id)

        if args.resume and path.exists():
            saved = json.loads(path.read_text())
            if any(saved.get(key) != value for key, value in header.items()):
                raise EvalError(f"{path.name} was made with other settings; run without --resume")
            results = [AnswerResult(**case) for case in saved["cases"]]
        done = {result.id for result in results}
        todo = [
            case
            for case in eval_set.cases
            if case.id not in done and (not args.case or case.id in args.case)
        ]
        print(f"{len(todo)} questions, model {llm.model}, prompt {PROMPT_VERSION}", flush=True)
        for case in todo:
            result = await run_case(SessionLocal, embedder, llm, workspace_id, case)
            results.append(result)
            _print_case(result)
            if args.case:
                print(json.dumps(asdict(result), indent=2, ensure_ascii=False))
                continue
            # Saved after every case: a run takes long enough to be interrupted.
            report = {
                **header,
                "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "summary": summarize(results),
                "cases": [asdict(r) for r in results],
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    except EvalError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        await llm.aclose()
        await embedder.aclose()
        await engine.dispose()

    if not args.case and results:
        print_report(results, summarize(results))
        if args.save_baseline:
            baseline = args.dataset.with_name(f"{args.dataset.stem}.answers.baseline.json")
            baseline.write_text(path.read_text())
            print(f"\nSaved the baseline to {baseline}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
