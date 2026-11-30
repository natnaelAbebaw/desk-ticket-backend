import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.timestamps import utcnow


class AnswerStatus(StrEnum):
    answered = "answered"
    # "I don't know". A normal result, not an error.
    no_answer = "no_answer"


class NoAnswerReason(StrEnum):
    # Search found no approved knowledge at all.
    no_sources = "no_sources"
    # The model read the sources and said they do not answer the question.
    not_answerable = "not_answerable"
    # Every attempt failed the checks in app/answers/checks.py.
    failed_checks = "failed_checks"
    # A cited source was edited, archived, or rejected while the model was writing.
    source_changed = "source_changed"


class AnswerRating(StrEnum):
    good = "good"
    bad = "bad"


class Answer(Base):
    """A draft answer an agent asked for, kept with everything needed to explain it:
    what was retrieved, what was cited, and which model and prompt wrote it.

    Drafts are for staff. Nothing here is ever sent to a customer automatically.
    """

    __tablename__ = "answers"
    __table_args__ = (Index("ix_answers_workspace_created_at", "workspace_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("workspaces.id", ondelete="CASCADE")
    )
    # Set when the draft is a reply to a ticket. CASCADE, unlike knowledge_sources: the
    # question column holds the ticket's text, which must go when the ticket goes.
    ticket_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("tickets.id", ondelete="CASCADE"), index=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    # What the model was asked: the agent's question, or the ticket's public text.
    question: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))
    no_answer_reason: Mapped[str | None] = mapped_column(String(32))
    answer: Mapped[str | None] = mapped_column(Text)
    # [{label, quote, source_id, source_title, source_version, chunk_id, heading}].
    # A snapshot, not foreign keys: chunks are rebuilt on every edit, and an old answer
    # must keep showing what it was based on.
    citations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    # Everything the model was given, cited or not: the same shape without quotes.
    # Shows whether a bad answer came from search or from the model.
    sources: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    # Search ran on keywords only, because the embedding model was down.
    degraded: Mapped[bool] = mapped_column(Boolean, default=False)
    model: Mapped[str] = mapped_column(String(100))
    prompt_version: Mapped[str] = mapped_column(String(32))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # Why attempts were rejected, if any were.
    problems: Mapped[list[str]] = mapped_column(JSONB, default=list)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    rating: Mapped[str | None] = mapped_column(String(8))
    rating_note: Mapped[str | None] = mapped_column(Text)
    rated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
