import uuid
from datetime import datetime

from pydantic import BaseModel, Field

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


class AnswerSourceRead(BaseModel):
    label: str = Field(description='What the answer text calls it, like "S1"')
    chunk_id: uuid.UUID
    source_id: uuid.UUID
    source_title: str
    source_version: int
    heading: str


class AnswerCitationRead(AnswerSourceRead):
    quote: str = Field(description="Checked to appear in the source")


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
    created_by: uuid.UUID | None
    created_at: datetime

    model_config = {"from_attributes": True}


class AnswerRate(BaseModel):
    rating: AnswerRating
    note: str | None = Field(default=None, max_length=2_000)
