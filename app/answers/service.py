"""Draft an answer for the API: search, write, check, save.

The database is used in two short sessions, before and after the model runs, never
during. A reply can take minutes on a CPU, and a connection held that long by each
waiting agent would soon empty the pool for everyone else.
"""

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.answers.checks import Citation
from app.answers.draft import Outcome, Progress, Reset, Token, draft
from app.answers.prompt import PROMPT_VERSION, Source
from app.core.errors import AppError
from app.embeddings import Embedder
from app.llm import LLM, LLMError
from app.models.answer import Answer, AnswerRating, AnswerStatus, NoAnswerReason
from app.models.knowledge import KnowledgeSource, KnowledgeStatus
from app.models.ticket import MessageType, Ticket, TicketMessage
from app.schemas.search import QUERY_MAX
from app.search import service as search_service

logger = logging.getLogger("app.answers")

# Chunks given to the model. Recall@5 is 0.97 in the retrieval eval; more chunks mean a
# longer wait and more chances to be led astray.
SOURCES = 5
# How much of a ticket goes into the prompt. The newest replies matter most.
TICKET_DESCRIPTION_CHARS = 3_000
TICKET_REPLIES = 6
TICKET_REPLY_CHARS = 1_000


@dataclass(frozen=True)
class Question:
    text: str  # what the model is asked
    search_query: str  # what search is asked (shorter: it has a length limit)
    ticket_id: uuid.UUID | None = None


@dataclass(frozen=True)
class Event:
    """Something a streaming client wants to know before the answer is finished."""

    name: str
    data: dict[str, Any]


Emit = Callable[[Event], Awaitable[None]]


async def ignore_events(event: Event) -> None:
    """For callers that only want the finished answer."""


async def question_from_ticket(
    session: AsyncSession, workspace_id: uuid.UUID, ticket_id: uuid.UUID
) -> Question:
    ticket = await session.get(Ticket, ticket_id)
    if ticket is None or ticket.workspace_id != workspace_id:
        raise AppError("not_found", "Ticket not found", status_code=404)
    newest_first = await session.scalars(
        select(TicketMessage)
        .where(
            TicketMessage.ticket_id == ticket.id,
            # Public replies only. Internal notes are written for colleagues, and the
            # draft is written for the customer: a note in the prompt could end up in it.
            TicketMessage.message_type == MessageType.reply.value,
        )
        .order_by(TicketMessage.created_at.desc())
        .limit(TICKET_REPLIES)
    )
    replies = list(reversed(newest_first.all()))

    # People are "Customer" and "Support". Names and emails help nobody answer, so the
    # model never sees them.
    lines = [f"Subject: {ticket.subject}"]
    if ticket.description:
        lines.append(f"Customer: {ticket.description[:TICKET_DESCRIPTION_CHARS]}")
    last_from_customer = ""
    for reply in replies:
        from_customer = reply.author_id == ticket.created_by
        who = "Customer" if from_customer else "Support"
        lines.append(f"{who}: {reply.body[:TICKET_REPLY_CHARS]}")
        if from_customer:
            last_from_customer = reply.body[:TICKET_REPLY_CHARS]
    # The customer's newest message is what needs answering, so it must survive the cut.
    query = " ".join(
        part
        for part in (
            ticket.subject,
            last_from_customer[: QUERY_MAX // 2],
            ticket.description,
        )
        if part
    )
    return Question("\n\n".join(lines), query[:QUERY_MAX], ticket.id)


async def produce_answer(
    factory: async_sessionmaker[AsyncSession],
    embedder: Embedder,
    llm: LLM,
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    question: Question,
    timeout_seconds: float,
    emit: Emit = ignore_events,
) -> Answer:
    """Runs to the end and returns the saved answer, reporting progress through `emit`.

    Raises AppError if the model is down or too slow; nothing is saved then.
    """
    started = time.monotonic()
    try:
        async with asyncio.timeout(timeout_seconds):
            sources, degraded = await _retrieve(factory, embedder, workspace_id, question)
            await emit(Event("sources", {"sources": [_source_json(s) for s in sources]}))
            outcome = await _write(llm, question, sources, emit)
    except TimeoutError as exc:
        logger.warning("answer timed out after %.0fs", timeout_seconds)
        raise AppError(
            "answer_timeout", "The answer took too long to write", status_code=504
        ) from exc
    except LLMError as exc:
        # The details (addresses, model names) are for our logs, not for API clients.
        logger.warning("language model unavailable: %s", exc)
        raise AppError(
            "llm_unavailable",
            "Answer generation is not available right now. Search still works.",
            status_code=503,
        ) from exc

    answer = await _save(
        factory,
        workspace_id=workspace_id,
        user_id=user_id,
        question=question,
        sources=sources,
        degraded=degraded,
        outcome=outcome,
        model=llm.model,
        duration_ms=round((time.monotonic() - started) * 1000),
    )
    # No question or answer text: logs are kept longer and seen by more people.
    logger.info(
        "answer %s status=%s reason=%s attempts=%d sources=%d duration_ms=%d",
        answer.id,
        answer.status,
        answer.no_answer_reason,
        answer.attempts,
        len(sources),
        answer.duration_ms,
    )
    return answer


async def get_answer(
    session: AsyncSession, workspace_id: uuid.UUID, answer_id: uuid.UUID
) -> Answer:
    answer = await session.get(Answer, answer_id)
    if answer is None or answer.workspace_id != workspace_id:
        raise AppError("not_found", "Answer not found", status_code=404)
    return answer


async def rate_answer(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    answer_id: uuid.UUID,
    *,
    rating: AnswerRating,
    note: str | None,
    user_id: uuid.UUID,
) -> Answer:
    answer = await get_answer(session, workspace_id, answer_id)
    answer.rating = rating.value
    answer.rating_note = note
    answer.rated_by = user_id
    await session.commit()
    return answer


async def retrieve_sources(
    session: AsyncSession, embedder: Embedder, workspace_id: uuid.UUID, query: str
) -> tuple[list[Source], bool]:
    """The numbered sources for a question. Shared with the eval."""
    result = await search_service.search(
        session, embedder, workspace_id=workspace_id, query=query, limit=SOURCES
    )
    sources = [
        Source(
            label=f"S{number}",
            chunk_id=hit.chunk_id,
            source_id=hit.source_id,
            source_title=hit.source_title,
            source_version=hit.source_version,
            heading=hit.heading,
            content=hit.content,
        )
        for number, hit in enumerate(result.hits, start=1)
    ]
    return sources, result.degraded


async def _retrieve(
    factory: async_sessionmaker[AsyncSession],
    embedder: Embedder,
    workspace_id: uuid.UUID,
    question: Question,
) -> tuple[list[Source], bool]:
    async with factory() as session:
        return await retrieve_sources(session, embedder, workspace_id, question.search_query)


async def _write(llm: LLM, question: Question, sources: list[Source], emit: Emit) -> Outcome:
    outcome: Outcome | None = None
    # aclosing: if emit raises or this task is cancelled (the client left, or the time is
    # up), the model is stopped now rather than when Python collects the generator.
    async with aclosing(draft(llm, question.text, sources)) as events:
        async for event in events:
            match event:
                case Progress():
                    data = {"stage": event.stage.value, "attempt": event.attempt}
                    await emit(Event("progress", data))
                case Token():
                    await emit(Event("token", {"text": event.text}))
                case Reset():
                    await emit(Event("reset", {}))
                case Outcome():
                    outcome = event
    assert outcome is not None  # draft always ends with one
    return outcome


async def _save(
    factory: async_sessionmaker[AsyncSession],
    *,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    question: Question,
    sources: list[Source],
    degraded: bool,
    outcome: Outcome,
    model: str,
    duration_ms: int,
) -> Answer:
    by_label = {source.label: source for source in sources}
    citations = [_citation_json(citation, by_label) for citation in outcome.citations]
    cited = {by_label[c["label"]] for c in citations}
    async with factory() as session:
        status, reason, text = outcome.status, outcome.reason, outcome.answer
        if cited and not await _still_current(session, workspace_id, cited):
            # Approved when we searched, not any more (or edited since). The answer may
            # repeat exactly what someone just withdrew, so it must not be shown.
            status, reason, text = AnswerStatus.no_answer, NoAnswerReason.source_changed, None
            citations = []
        answer = Answer(
            workspace_id=workspace_id,
            ticket_id=question.ticket_id,
            created_by=user_id,
            question=question.text,
            status=status.value,
            no_answer_reason=reason.value if reason else None,
            answer=text,
            citations=citations,
            sources=[_source_json(source) for source in sources],
            degraded=degraded,
            model=model,
            prompt_version=PROMPT_VERSION,
            attempts=outcome.attempts,
            problems=outcome.problems,
            prompt_tokens=outcome.prompt_tokens,
            output_tokens=outcome.output_tokens,
            duration_ms=duration_ms,
        )
        session.add(answer)
        await session.commit()
        return answer


async def _still_current(
    session: AsyncSession, workspace_id: uuid.UUID, cited: set[Source]
) -> bool:
    rows = await session.execute(
        select(KnowledgeSource.id, KnowledgeSource.version).where(
            KnowledgeSource.workspace_id == workspace_id,
            KnowledgeSource.status == KnowledgeStatus.approved.value,
            KnowledgeSource.id.in_({source.source_id for source in cited}),
        )
    )
    current = {(source_id, version) for source_id, version in rows.all()}
    return all((source.source_id, source.source_version) in current for source in cited)


def _source_json(source: Source) -> dict[str, Any]:
    return {
        "label": source.label,
        "chunk_id": str(source.chunk_id),
        "source_id": str(source.source_id),
        "source_title": source.source_title,
        "source_version": source.source_version,
        "heading": source.heading,
    }


def _citation_json(citation: Citation, by_label: dict[str, Source]) -> dict[str, Any]:
    source = by_label[citation.label]
    return {**_source_json(source), "quote": citation.quote}
