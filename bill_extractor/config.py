"""Runtime settings, read from environment variables (or a .env file)."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BackendName = Literal["mock", "anthropic", "openai", "ollama"]
MIN_API_KEY_LENGTH = 24


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Which model provider to call.
    backend: BackendName = Field("mock", alias="BILLX_BACKEND")

    # Anthropic (Claude)
    anthropic_api_key: str | None = Field(None, alias="ANTHROPIC_API_KEY")
    anthropic_model: str = Field("claude-sonnet-5-5", alias="BILLX_ANTHROPIC_MODEL")
    # prompt (JSON requested in the prompt; default) | json_schema (structured output) |
    # tool (forced tool call). A rejected mode falls back to json_schema, tool, then prompt.
    anthropic_output_mode: Literal["json_schema", "tool", "prompt"] = Field(
        "prompt", alias="BILLX_ANTHROPIC_OUTPUT_MODE"
    )

    # OpenAI or any OpenAI-compatible server (vLLM, LM Studio, ...)
    openai_api_key: str | None = Field(None, alias="OPENAI_API_KEY")
    openai_base_url: str | None = Field(None, alias="OPENAI_BASE_URL")
    openai_model: str | None = Field(None, alias="BILLX_OPENAI_MODEL")
    openai_response_format: Literal["json_schema", "json_object", "none"] = Field(
        "json_schema", alias="BILLX_OPENAI_RESPONSE_FORMAT"
    )

    # Ollama (uses its OpenAI-compatible endpoint)
    ollama_base_url: str = Field("http://localhost:11434/v1", alias="OLLAMA_BASE_URL")
    ollama_model: str = Field("qwen2.5vl:3b", alias="BILLX_OLLAMA_MODEL")

    # Where `python -m bill_extractor` listens. docker compose publishes BILLX_PORT too.
    host: str = Field("127.0.0.1", alias="BILLX_HOST")
    port: int = Field(8000, alias="BILLX_PORT", ge=1, le=65535)

    # Input handling
    max_pages: int = Field(3, alias="BILLX_MAX_PAGES", ge=1, le=10)
    # 1568 px on the long side: Claude downscales anything larger anyway, and it is
    # enough resolution for bill text at A4.
    max_image_side: int = Field(1568, alias="BILLX_MAX_IMAGE_SIDE", ge=512, le=4096)
    max_upload_mb: float = Field(10.0, alias="BILLX_MAX_UPLOAD_MB", gt=0)

    # Decoded-image size cap, in megapixels. Stops decompression bombs before they are decoded.
    max_image_megapixels: float = Field(40.0, alias="BILLX_MAX_IMAGE_MEGAPIXELS", gt=0)
    # Photos whose edge-sharpness score falls below this fail the input_quality check, so the
    # result is flagged for review. 0 disables the check. See DECISIONS.md for the calibration.
    blur_threshold: float = Field(2.0, alias="BILLX_BLUR_THRESHOLD", ge=0)

    # Model calls
    # Attempts per bill: the first answer plus repair attempts when the reply is not valid JSON
    # or does not match the schema (errors are fed back to the model).
    max_attempts: int = Field(2, alias="BILLX_MAX_ATTEMPTS", ge=1, le=5)
    timeout_s: float = Field(90.0, alias="BILLX_TIMEOUT_S", gt=0)
    # Retries of transient provider errors (connection, 408, 409, 429, 5xx), with exponential
    # backoff, done by the provider SDK inside each attempt.
    provider_retries: int = Field(2, alias="BILLX_PROVIDER_RETRIES", ge=0, le=10)
    max_output_tokens: int = Field(4096, alias="BILLX_MAX_OUTPUT_TOKENS", ge=256)

    # Comma-separated origins allowed to call the API from a browser, e.g.
    # "https://app.example.com". Empty (default) means same-origin only: the bundled UI is
    # served by the API itself and needs no CORS. "*" allows any origin (no credentials).
    cors_origins: str = Field("", alias="BILLX_CORS_ORIGINS")

    # --- Protection for a public deployment (see DEPLOY.md) ---
    # Comma-separated API keys. When set, every /v1/ route needs one, sent as
    # "Authorization: Bearer <key>" or "X-API-Key: <key>". Empty (default) leaves the API
    # open, which is fine on localhost or for the mock demo, not for a real model on a
    # public URL. Each key must be at least 24 characters; make one with `make api-key`.
    api_keys: str = Field("", alias="BILLX_API_KEYS")
    # Bearer token for GET /metrics. Unset: /metrics accepts any API key, or is open when
    # no API keys are set either.
    metrics_token: str | None = Field(None, alias="BILLX_METRICS_TOKEN")
    # Extractions per client (an API key, or an IP address when auth is off), counted over
    # a sliding 60 seconds and a sliding 24 hours. 0 turns a limit off.
    rate_limit_per_minute: int = Field(10, alias="BILLX_RATE_LIMIT_PER_MINUTE", ge=0)
    rate_limit_per_day: int = Field(200, alias="BILLX_RATE_LIMIT_PER_DAY", ge=0)
    # Model calls running at once in this process. Further requests wait up to
    # BILLX_QUEUE_TIMEOUT_S for a free slot, then get 503 with Retry-After.
    max_concurrent_extractions: int = Field(
        4, alias="BILLX_MAX_CONCURRENT_EXTRACTIONS", ge=1, le=64
    )
    queue_timeout_s: float = Field(20.0, alias="BILLX_QUEUE_TIMEOUT_S", ge=0)
    # Estimated model spend per UTC day, in US dollars, after which extraction answers 503
    # until midnight UTC. 0 (default) means no limit. Needs a model listed in pricing.py.
    daily_budget_usd: float = Field(0.0, alias="BILLX_DAILY_BUDGET_USD", ge=0)

    @field_validator(
        "anthropic_api_key",
        "openai_api_key",
        "openai_base_url",
        "openai_model",
        "metrics_token",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value):
        """`OPENAI_BASE_URL=` copied from .env.example means "not set", not an empty URL."""
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("api_keys")
    @classmethod
    def _keys_are_long(cls, value: str) -> str:
        """Refuse to start with a guessable key rather than run with weak protection."""
        for key in (k.strip() for k in value.split(",")):
            if key and len(key) < MIN_API_KEY_LENGTH:
                raise ValueError(
                    f"every key in BILLX_API_KEYS must be at least {MIN_API_KEY_LENGTH} "
                    "characters; generate one with `make api-key`"
                )
        return value

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def api_key_list(self) -> list[str]:
        return [k.strip() for k in self.api_keys.split(",") if k.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
