import json
from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_WEAK_SECRETS = {"change-me", "changeme", "replace-me", "secret", "password"}


class Settings(BaseSettings):
    app_name: str = "desk-ticket-api"
    environment: Literal["local", "staging", "production"] = "local"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"
    database_url: str = "postgresql+asyncpg://desk:desk@localhost:5432/desk"
    redis_url: str = "redis://localhost:6379/0"
    secret_key: str = "change-me"
    access_token_ttl_minutes: int = Field(default=60, ge=1, le=1440)
    # Ingestion worker. See app/ingestion/worker.py.
    # Seconds to sleep when no job is due. Lower means faster pickup, more idle queries.
    ingestion_poll_seconds: float = Field(default=1.0, gt=0)
    # How long a claimed job is reserved. Must be longer than the slowest job, or a
    # second worker will start the same job while the first is still on it.
    ingestion_lease_seconds: int = Field(default=300, ge=10)
    ingestion_max_attempts: int = Field(default=5, ge=1)
    # Embeddings. See app/embeddings/.
    # "ollama" runs an open-source model locally over HTTP; "fake" is a deterministic
    # stand-in for tests that never touches the network.
    embedding_provider: Literal["ollama", "fake"] = "ollama"
    # Stored on every chunk it embeds. Changing it makes existing vectors stale; run
    # `make reembed` afterwards. A model with a different output size also needs a
    # migration (see EMBEDDING_DIMENSIONS in app/models/ingestion.py).
    embedding_model: str = "nomic-embed-text"
    ollama_url: str = "http://localhost:11434"
    # Texts sent per request. Bigger batches mean fewer round trips but a longer wait
    # per call and more work lost if one call fails.
    embedding_batch_size: int = Field(default=32, ge=1, le=512)
    embedding_timeout_seconds: float = Field(default=60.0, gt=0)
    # nomic-embed-text was trained with these task prefixes, and retrieval quality drops
    # without them. Other models use different ones (or none): set both to "" then.
    embedding_document_prefix: str = "search_document: "
    embedding_query_prefix: str = "search_query: "
    # Answer generation. See app/llm/ and app/answers/. Uses ollama_url above.
    llm_provider: Literal["ollama", "fake"] = "ollama"
    llm_model: str = "qwen3:4b"
    # Whether the model reasons before replying. Slower but more careful. "off" is risky
    # with qwen3: some Ollama versions then ignore the JSON format
    # (github.com/ollama/ollama/issues/14645). "default" sends nothing, which models that
    # cannot think need.
    llm_think: Literal["on", "off", "default"] = "on"
    # Room for the prompt, the thinking, and the answer together. Five chunks are about
    # 3,000 tokens at most, plus the ticket.
    llm_context_tokens: int = Field(default=12_288, ge=2_048)
    # Thinking counts towards this too.
    llm_max_output_tokens: int = Field(default=6_144, ge=256)
    # For the whole answer, including a retry. On a laptop CPU minutes are normal.
    llm_timeout_seconds: float = Field(default=900.0, gt=0)
    # Live data for the agent's tools. See app/live/ and app/agent/.
    # "demo" answers from fictional records for the demo workspaces; "none" turns the
    # tools off, so ticket drafts use the knowledge base only.
    live_data_provider: Literal["demo", "none"] = "demo"
    # Tool calls per draft. Each one is a full model step (minutes on a CPU), and a
    # support question rarely needs more than two lookups.
    agent_max_tool_calls: int = Field(default=4, ge=1, le=10)
    # One lookup in the company system. Much shorter than the model's limit: a slow
    # lookup is an outage to report, not something to wait out.
    tool_timeout_seconds: float = Field(default=10.0, gt=0)
    # Which implementation runs the agent loop: our own (app/agent/loop.py) or the
    # LangGraph one (app/agent/graph.py). Same tools, guards, and events either way.
    agent_engine: Literal["loop", "langgraph"] = "loop"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])
    log_level: str = "INFO"
    log_json: bool = False

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, value: object) -> object:
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                return json.loads(raw)
            return [item.strip() for item in raw.split(",") if item.strip()]
        return value

    @model_validator(mode="after")
    def reject_unsafe_production_config(self) -> "Settings":
        if self.environment != "production":
            return self
        if self.debug:
            raise ValueError("DEBUG must be false in production")
        if len(self.secret_key) < 32 or self.secret_key.lower() in _WEAK_SECRETS:
            raise ValueError("SECRET_KEY must be a unique value of at least 32 characters")
        if self.embedding_provider == "fake":
            # Fake vectors would make search silently return nonsense.
            raise ValueError("EMBEDDING_PROVIDER=fake is for tests only")
        if self.llm_provider == "fake":
            raise ValueError("LLM_PROVIDER=fake is for tests only")
        if self.live_data_provider == "demo":
            # Fictional balances and orders would end up in real customers' drafts.
            raise ValueError("LIVE_DATA_PROVIDER=demo is for the demo data only")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
