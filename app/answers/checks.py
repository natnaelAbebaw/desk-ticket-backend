"""Decide, in code, whether a model's reply may be shown.

The model is asked to cite exact quotes, and here each quote is looked up in the source
it names. That catches invented sources and invented quotes, the usual shape of a
made-up answer. It does not prove that the answer reads the quote correctly; a person
reviews every draft, and milestone 8 measures that.
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from app.answers.prompt import Source

ANSWER_MAX_CHARS = 4_000
# Fewer words than this match almost any source by accident ("the card").
MIN_QUOTE_WORDS = 3

# [S1], [T2], [S1, T3], or a bare [1] (read as S1, the older spelling).
_MARKER = re.compile(r"\[\s*([ST]?\d+(?:\s*[,;]\s*[ST]?\d+)*)\s*\]", re.IGNORECASE)
_LABEL = re.compile(r"([ST]?)(\d+)", re.IGNORECASE)
_WORD = re.compile(r"\w+")


class Citation(BaseModel):
    source: str
    quote: str

    @property
    def label(self) -> str:
        """The label in our spelling: the model may write "[S1]", "s1", "t2", or "1"."""
        label = self.source.strip(" []").upper()
        return f"S{label}" if label.isdigit() else label


class Reply(BaseModel):
    answerable: bool
    citations: list[Citation] = []
    answer: str = ""


@dataclass(frozen=True)
class CheckedReply:
    """Either a usable reply, or the problems that make it unusable (never both)."""

    reply: Reply | None
    problems: list[str]


def check_reply(text: str, sources: Sequence[Source], *, truncated: bool = False) -> CheckedReply:
    if truncated:
        return CheckedReply(None, ["the reply was cut off before it was complete"])
    try:
        reply = Reply.model_validate_json(_json_object(text))
    except ValidationError:
        return CheckedReply(None, ["the reply was not valid JSON in the required shape"])
    if not reply.answerable:
        # "I don't know" needs no evidence. Whatever else was written is dropped.
        return CheckedReply(Reply(answerable=False), [])
    problems = [*check_citations(reply.citations, sources), *_check_answer(reply)]
    return CheckedReply(None if problems else reply, problems)


def check_citations(citations: Sequence[Citation], sources: Sequence[Source]) -> list[str]:
    if not citations:
        return ["no citations were given"]
    by_label = {source.label: source for source in sources}
    problems = []
    for citation in citations:
        source = by_label.get(citation.label)
        if source is None:
            problems.append(f"source {citation.source!r} does not exist")
        elif len(_WORD.findall(citation.quote)) < MIN_QUOTE_WORDS:
            problems.append(f"the quote from {source.label} is too short: {_short(citation.quote)}")
        elif not quote_in(citation.quote, source):
            problems.append(
                f"this quote does not appear in {source.label}: {_short(citation.quote)}"
            )
    return problems


def quote_in(quote: str, source: Source) -> bool:
    """Is the quote in the source, ignoring case, punctuation, and line breaks?

    Compared as whole words, so Markdown marks, curly quotes, and wrapped lines do not
    matter, but every word and number does, in order: "2.6 percent" cannot pass as
    "26 percent", because "2.6" is the two words "2 6".
    """
    wanted = f" {normalize(quote)} "
    return wanted in f" {normalize(source.content)} " or (
        wanted in f" {normalize(source.heading)} "
    )


def cited_labels(text: str) -> set[str]:
    """The labels in [S1], [T1], [S1, T3], or [1] markers."""
    return {
        f"{(letter or 'S').upper()}{int(number)}"
        for match in _MARKER.finditer(text)
        for letter, number in _LABEL.findall(match.group(1))
    }


def _check_answer(reply: Reply) -> list[str]:
    answer = reply.answer.strip()
    if not answer:
        return ["the answer was empty"]
    if len(answer) > ANSWER_MAX_CHARS:
        return ["the answer was too long"]
    # A marker in the text must have a citation, or its claim was never checked.
    checked = {citation.label for citation in reply.citations}
    unchecked = sorted(cited_labels(answer) - checked)
    return [f"the answer mentions {label} but does not cite it" for label in unchecked]


def normalize(text: str) -> str:
    # NFKC folds look-alikes, such as non-breaking spaces and full-width digits.
    return " ".join(_WORD.findall(unicodedata.normalize("NFKC", text).lower()))


def _json_object(text: str) -> str:
    """The outermost {...}. Tolerates a ```json fence around it."""
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if 0 <= start < end else text


def _short(text: str) -> str:
    return repr(text if len(text) <= 120 else text[:117] + "...")
