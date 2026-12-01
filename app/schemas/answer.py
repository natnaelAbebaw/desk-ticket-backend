import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.answers.prompt import SourceKind
from app.models.answer import AnswerRating, AnswerStatus, NoAnswerReason
from app.schemas.search import QUERY_MAX


class AnswerOptions(BaseModel):
    stream: bool = Field(
        default=True,
        description="True: server-sent events as the answer is written. "
        "False: one JSON response when it is finished.",
    )


class AnswerRequest(AnswerOptions):
    question: str = Field(min_length=1, max_length=QUERY_MAX)


class TicketAnswerOptions(AnswerOptions):
    use_tools: bool = Field(
        default=True,
        description="Look up the requester's live account data first, if their account "
        "is linked. False: answer from the knowledge base only.",
    )


class AnswerSourceRead(BaseModel):
    label: str = Field(description='What the answer text calls it: "S1" or "T1"')
    kind: SourceKind = Field(
        # Answers saved before tools existed have no kind: they are all knowledge.
        default=SourceKind.knowledge,
        description="knowledge: a help article chunk. tool: a live lookup (see steps).",
    )
    chunk_id: uuid.UUID | None
    source_id: uuid.UUID | None
    source_title: str = Field(description="The article's title, or the tool's name")
    source_version: int | None
    heading: str


class AnswerCitationRead(AnswerSourceRead):
    quote: str = Field(description="Checked to appear in the source")


class AnswerStepRead(BaseModel):
    position: int = Field(description="Which step of the agent loop asked for it")
    tool: str
    args: dict[str, Any]
    label: str | None = Field(description="T1, T2, ...; null when nothing ran")
    ok: bool
    result: str = Field(description="Exactly what the model saw")
    duration_ms: int

    model_config = {"from_attributes": True}


class AnswerRead(BaseModel):
    id: uuid.UUID
    ticket_id: uuid.UUID | None
    question: str
    status: AnswerStatus
    no_answer_reason: NoAnswerReason | None
    answer: str | None
    citations: list[AnswerCitationRead]
    sources: list[AnswerSourceRead] = Field(description="Everything the model was given")
    degraded: bool
    model: str
    prompt_version: str
    attempts: int
    problems: list[str] = Field(description="Why rejected attempts were rejected")
    prompt_tokens: int
    output_tokens: int
    duration_ms: int
    rating: AnswerRating | None
    rating_note: str | None
    account_ref: str | None = Field(description="Whose live data the agent read, if any")
    agent_version: str | None
    steps: list[AnswerStepRead] = Field(description="The agent's lookups, in order")
    created_by: uuid.UUID | None
    created_at: datetime

    model_config = {"from_attributes": True}


class AnswerRate(BaseModel):
    rating: AnswerRating
    note: str | None = Field(default=None, max_length=2_000)
