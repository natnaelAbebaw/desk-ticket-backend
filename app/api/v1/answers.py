"""HTTP routes for draft answers.

Staff only: drafts quote internal knowledge and are unreviewed. Plain members (the
customers' side) get 403, and nothing is ever sent to them automatically.

Ticket drafts also run the agent (app/agent/): if the requester's account is linked, it
looks up their live data first. Plain questions do not, since there is no customer.
"""

import logging
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.answers import service as answer_service
from app.answers.service import Event, Question
from app.api.deps import (
    get_embedder,
    get_live_data,
    get_llm,
    rate_limit_default,
    rate_limit_writes,
    require_role,
)
from app.api.sse import Send, sse_response
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.db.session import get_db, get_session_factory
from app.embeddings import Embedder
from app.live import LiveData
from app.llm import LLM
from app.models.workspace import WorkspaceMember, WorkspaceRole
from app.schemas.answer import AnswerRate, AnswerRead, AnswerRequest, TicketAnswerOptions

logger = logging.getLogger("app.answers")

Staff = Annotated[
    WorkspaceMember,
    Depends(require_role(WorkspaceRole.owner, WorkspaceRole.admin, WorkspaceRole.agent)),
]

router = APIRouter(dependencies=[Depends(rate_limit_default)])
# Mounted under /workspaces/{workspace_id}/tickets, next to the ticket routes.
ticket_router = APIRouter(dependencies=[Depends(rate_limit_default)])

# Both POST routes answer in one of two forms, which OpenAPI cannot infer.
_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "stream=false: the finished answer. stream=true: events `sources`, "
        "`progress`, `tool_call` and `tool_result` (ticket drafts with a linked account), "
        "`token`, `reset` (discard the text so far), then `done` (the finished answer) or "
        "`error`. Only `done` is final.",
        "model": AnswerRead,
        "content": {"text/event-stream": {}},
    }
}


class AnswerMaker:
    """What both POST routes need, gathered by one dependency."""

    def __init__(
        self,
        member: Staff,
        session: Annotated[AsyncSession, Depends(get_db)],
        factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
        embedder: Annotated[Embedder, Depends(get_embedder)],
        llm: Annotated[LLM, Depends(get_llm)],
        live: Annotated[LiveData | None, Depends(get_live_data)],
        settings: Annotated[Settings, Depends(get_settings)],
    ) -> None:
        self.workspace_id = member.workspace_id
        self.user_id = member.user_id
        self.session = session
        self._factory = factory
        self._embedder = embedder
        self._llm = llm
        self._live = live
        self._settings = settings

    async def respond(
        self, question: Question, *, stream: bool, use_tools: bool = False
    ) -> AnswerRead | StreamingResponse:
        # The permission checks above read from the request's session, which keeps its
        # connection until the response ends: minutes from now. End the transaction, so
        # the connection goes back to the pool while the model works.
        await self.session.commit()
        # Without a connector the service skips the lookups.
        live = self._live if use_tools else None
        if not stream:
            return await self._make(question, live)

        async def work(send: Send) -> None:
            async def emit(event: Event) -> None:
                await send(event.name, event.data)

            try:
                answer = await self._make(question, live, emit)
            except AppError as exc:
                # The 200 status went out with the first event, so errors that happen
                # later have to travel inside the stream.
                await send("error", {"code": exc.code, "message": exc.message})
            except Exception:
                logger.exception("unhandled error while streaming an answer")
                await send("error", {"code": "internal_error", "message": "Internal server error"})
            else:
                await send("done", answer.model_dump(mode="json"))

        return sse_response(work)

    async def _make(
        self,
        question: Question,
        live: LiveData | None,
        emit: answer_service.Emit = answer_service.ignore_events,
    ) -> AnswerRead:
        answer = await answer_service.produce_answer(
            self._factory,
            self._embedder,
            self._llm,
            workspace_id=self.workspace_id,
            user_id=self.user_id,
            question=question,
            timeout_seconds=self._settings.llm_timeout_seconds,
            emit=emit,
            live=live,
            max_tool_calls=self._settings.agent_max_tool_calls,
            tool_timeout_seconds=self._settings.tool_timeout_seconds,
            agent_engine=self._settings.agent_engine,
        )
        return AnswerRead.model_validate(answer)


Maker = Annotated[AnswerMaker, Depends()]


# response_model=None: the handler returns either a model or a stream, and FastAPI must
# not try to validate the stream.
@router.post(
    "",
    response_model=None,
    responses=_RESPONSES,
    dependencies=[Depends(rate_limit_writes)],
)
async def ask_question(payload: AnswerRequest, maker: Maker) -> AnswerRead | StreamingResponse:
    """Answer a question from this workspace's approved knowledge, or say it is not known."""
    question = Question(text=payload.question, search_query=payload.question)
    return await maker.respond(question, stream=payload.stream)


@ticket_router.post(
    "/{ticket_id}/answers",
    response_model=None,
    responses=_RESPONSES,
    dependencies=[Depends(rate_limit_writes)],
)
async def draft_ticket_reply(
    ticket_id: uuid.UUID, payload: TicketAnswerOptions, maker: Maker
) -> AnswerRead | StreamingResponse:
    """Draft a reply to a ticket from its public text, and from the requester's live
    account data if their account is linked. The draft is not posted: an agent reviews
    it and sends their own reply."""
    question = await answer_service.question_from_ticket(
        maker.session, maker.workspace_id, ticket_id
    )
    return await maker.respond(question, stream=payload.stream, use_tools=payload.use_tools)


@router.get("/{answer_id}", response_model=AnswerRead)
async def get_answer(
    answer_id: uuid.UUID, member: Staff, session: AsyncSession = Depends(get_db)
) -> AnswerRead:
    answer = await answer_service.get_answer(session, member.workspace_id, answer_id)
    return AnswerRead.model_validate(answer)


# PUT: rating again replaces the rating, so repeating a request changes nothing.
@router.put(
    "/{answer_id}/rating",
    response_model=AnswerRead,
    dependencies=[Depends(rate_limit_writes)],
)
async def rate_answer(
    answer_id: uuid.UUID,
    payload: AnswerRate,
    member: Staff,
    session: AsyncSession = Depends(get_db),
) -> AnswerRead:
    """Say whether a draft was good. Bad ones become eval cases."""
    answer = await answer_service.rate_answer(
        session,
        member.workspace_id,
        answer_id,
        rating=payload.rating,
        note=payload.note,
        user_id=member.user_id,
    )
    return AnswerRead.model_validate(answer)
