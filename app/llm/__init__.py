"""Talking to a large language model.

- base.py: the LLM interface the rest of the app codes against, and LLMError.
- ollama.py: the real one, an open-source model served by Ollama over HTTP.
- fake.py: a scripted LLM for tests (no network, no cost, never flaky).

Only build_llm below knows which provider is configured, like build_embedder does for
embeddings. Swapping in a hosted API later means adding one class and one branch here.
"""

from app.core.config import Settings
from app.llm.base import LLM, Done, LLMError, Message, TextDelta, ThinkingDelta
from app.llm.fake import FakeLLM
from app.llm.ollama import OllamaLLM

__all__ = [
    "LLM",
    "Done",
    "FakeLLM",
    "LLMError",
    "Message",
    "OllamaLLM",
    "TextDelta",
    "ThinkingDelta",
    "build_llm",
]


def build_llm(settings: Settings) -> LLM:
    if settings.llm_provider == "fake":
        return FakeLLM()
    return OllamaLLM(
        base_url=settings.ollama_url,
        model=settings.llm_model,
        think={"on": True, "off": False, "default": None}[settings.llm_think],
        context_tokens=settings.llm_context_tokens,
        max_output_tokens=settings.llm_max_output_tokens,
        timeout_seconds=settings.llm_timeout_seconds,
    )
