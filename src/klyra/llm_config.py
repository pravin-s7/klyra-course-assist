"""Shared LLM factory and centralized model configuration for all Klyra agents.

All agents default to ``KLYRA_MODEL`` (env var, default
``gemini-3.5-flash-lite``).  Per-role overrides (model and temperature) allow
routing low-stakes tasks to fast models and high-stakes verification/solving
roles to stronger reasoning models with deterministic decoding:

  - ``KLYRA_PARSER_MODEL`` / ``KLYRA_PARSER_TEMPERATURE`` (default 0.0)
  - ``KLYRA_CREATOR_MODEL`` / ``KLYRA_CREATOR_TEMPERATURE`` (default 0.35)
  - ``KLYRA_REVIEWER_MODEL`` / ``KLYRA_REVIEWER_TEMPERATURE`` (default 0.1)
  - ``KLYRA_VERIFIER_MODEL`` / ``KLYRA_VERIFIER_TEMPERATURE`` (default 0.0)
  - ``KLYRA_CODING_LLM_MODEL`` / ``KLYRA_CODING_TEMPERATURE`` (default 0.25)
  - ``KLYRA_CODING_REVIEWER_MODEL`` / ``KLYRA_CODING_REVIEWER_TEMPERATURE`` (default 0.1)
  - ``KLYRA_CODING_VERIFIER_MODEL`` / ``KLYRA_CODING_VERIFIER_TEMPERATURE`` (default 0.0)
  - ``KLYRA_TEACHING_MODEL`` / ``KLYRA_TEACHING_TEMPERATURE`` (default 0.45)
  - ``KLYRA_FORMATTER_MODEL`` / ``KLYRA_FORMATTER_TEMPERATURE`` (default 0.0)
  - ``KLYRA_VISION_MODEL`` (diagram visual verification; falls back to parser/verifier/default)
  - ``KLYRA_VERIFIER_THINKING_BUDGET`` (optional integer token budget for direct Gemini SDK calls)

Retry/timeout configuration is centralised in ``klyra.core.retry``.
"""
from __future__ import annotations

from contextlib import contextmanager
import contextvars
import os
from typing import Iterator

from klyra.core.retry import sdk_retry_options

_ESCALATION_LEVEL: contextvars.ContextVar[int] = contextvars.ContextVar(
    "_KLYRA_ESCALATION_LEVEL", default=0
)


def current_escalation_level() -> int:
    """Return the active automated retry escalation level (0 = default)."""
    return max(0, int(_ESCALATION_LEVEL.get()))


@contextmanager
def llm_escalation_context(level: int) -> Iterator[None]:
    """Temporarily elevate LLM tier and lower temperature for automated repair attempts."""
    token = _ESCALATION_LEVEL.set(max(0, int(level)))
    try:
        yield
    finally:
        _ESCALATION_LEVEL.reset(token)


# ── Centralized Default Model Identifiers ───────────────────────────
DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_PARSER_MODEL = DEFAULT_MODEL
DEFAULT_CHAT_MODEL = DEFAULT_MODEL
DEFAULT_VOICE_MODEL = "gemini-3.1-flash-live-preview"
DEFAULT_EMBEDDING_MODEL = "gemini-embedding-2-preview"
DEFAULT_VISION_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.0-flash",
)

DEFAULT_ROLE_TEMPERATURES: dict[str, float] = {
    "default": 0.2,
    "parser": 0.0,
    "creator": 0.35,
    "reviewer": 0.1,
    "verifier": 0.0,
    "coding_creator": 0.25,
    "coding_reviewer": 0.1,
    "coding_verifier": 0.0,
    "teaching_creator": 0.45,
    "formatter": 0.0,
}


def strip_provider_prefix(model: str) -> str:
    """Remove leading provider prefix like ``gemini/`` or ``models/`` for direct SDK calls."""
    cleaned = (model or "").strip()
    for prefix in ("gemini/",):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
    return cleaned.strip()


def resolve_model_name(
    *env_vars: str,
    default: str = DEFAULT_MODEL,
    with_provider_prefix: bool = False,
    prefix: str = "gemini/",
) -> str:
    """Resolve the first non-empty env var in *env_vars*, falling back to *default*."""
    raw = ""
    for var in env_vars:
        val = (os.environ.get(var) or "").strip()
        if val:
            raw = val
            break
    if not raw:
        raw = default
    if with_provider_prefix:
        return raw if "/" in raw else f"{prefix}{raw}"
    return strip_provider_prefix(raw)


def resolve_temperature(env_var: str | None, *, default: float) -> float:
    """Resolve a role temperature from *env_var* (then ``KLYRA_LLM_TEMPERATURE``), clamped to [0.0, 2.0]."""
    candidates = [env_var, "KLYRA_LLM_TEMPERATURE"] if env_var else ["KLYRA_LLM_TEMPERATURE"]
    for var in candidates:
        raw = (os.environ.get(var) or "").strip()
        if not raw:
            continue
        try:
            return max(0.0, min(2.0, float(raw)))
        except ValueError:
            continue
    return max(0.0, min(2.0, float(default)))


def resolve_thinking_budget(env_var: str = "KLYRA_VERIFIER_THINKING_BUDGET") -> int | None:
    """Return an optional positive integer Gemini thinking token budget, or ``None``."""
    raw = (os.environ.get(env_var) or os.environ.get("KLYRA_THINKING_BUDGET") or "").strip()
    if not raw:
        return None
    try:
        budget = int(raw)
        return budget if budget >= 0 else None
    except ValueError:
        return None


def vision_candidate_models() -> list[str]:
    """Ordered, deduplicated Gemini vision model candidates for diagram QA/repair."""
    candidates = [
        os.environ.get("KLYRA_VISION_MODEL"),
        os.environ.get("KLYRA_PARSER_MODEL"),
        os.environ.get("KLYRA_VERIFIER_MODEL"),
        os.environ.get("KLYRA_MODEL"),
        os.environ.get("KLYRA_LLM_MODEL"),
        DEFAULT_MODEL,
        *DEFAULT_VISION_FALLBACK_MODELS,
    ]
    models: list[str] = []
    for raw in candidates:
        if not raw:
            continue
        clean = strip_provider_prefix(raw)
        if clean and clean not in models:
            models.append(clean)
    return models


def _make_llm(
    env_var: str,
    *,
    fallback_env_vars: tuple[str, ...] = (),
    role: str = "default",
    temp_env_var: str | None = None,
    prefix: str = "gemini/",
):
    """Create a CrewAI LLM with role-aware model selection, temperature, and retry escalation.

    Falls back through *env_var* -> *fallback_env_vars* -> ``KLYRA_LLM_MODEL``
    -> ``KLYRA_MODEL`` -> ``DEFAULT_MODEL``. When ``llm_escalation_context(level)``
    is active (level >= 1), escalates via ``KLYRA_ESCALATION_MODEL`` /
    ``KLYRA_ESCALATION_PRO_MODEL`` / ``KLYRA_VERIFIER_MODEL`` and tightens temperature.
    """
    from crewai import LLM

    esc_level = current_escalation_level()
    if esc_level >= 2:
        model_chain = (
            "KLYRA_ESCALATION_PRO_MODEL",
            "KLYRA_ESCALATION_MODEL",
            "KLYRA_VERIFIER_MODEL",
            env_var,
            *fallback_env_vars,
            "KLYRA_LLM_MODEL",
            "KLYRA_MODEL",
        )
    elif esc_level == 1:
        model_chain = (
            "KLYRA_ESCALATION_MODEL",
            "KLYRA_VERIFIER_MODEL",
            env_var,
            *fallback_env_vars,
            "KLYRA_LLM_MODEL",
            "KLYRA_MODEL",
        )
    else:
        model_chain = (
            env_var,
            *fallback_env_vars,
            "KLYRA_LLM_MODEL",
            "KLYRA_MODEL",
        )

    model = resolve_model_name(
        *model_chain,
        default=DEFAULT_MODEL,
        with_provider_prefix=True,
        prefix=prefix,
    )
    temperature = resolve_temperature(
        temp_env_var,
        default=DEFAULT_ROLE_TEMPERATURES.get(role, DEFAULT_ROLE_TEMPERATURES["default"]),
    )
    if esc_level >= 2:
        temperature = 0.0
    elif esc_level == 1:
        temperature = min(temperature, 0.1)
    return LLM(
        model=model,
        temperature=temperature,
        client_params={"http_options": sdk_retry_options()},
    )


def default_llm():
    """Fallback LLM for general agents."""
    return _make_llm("KLYRA_LLM_MODEL", role="default")


def parser_llm():
    """Deterministic LLM for document parsing and syllabus indexing."""
    return _make_llm(
        "KLYRA_PARSER_MODEL",
        role="parser",
        temp_env_var="KLYRA_PARSER_TEMPERATURE",
    )


def creator_llm():
    """LLM for question-paper creation and revision."""
    return _make_llm(
        "KLYRA_CREATOR_MODEL",
        role="creator",
        temp_env_var="KLYRA_CREATOR_TEMPERATURE",
    )


def reviewer_llm():
    """Low-temperature LLM for discrepancy and ambiguity review."""
    return _make_llm(
        "KLYRA_REVIEWER_MODEL",
        fallback_env_vars=("KLYRA_VERIFIER_MODEL",),
        role="reviewer",
        temp_env_var="KLYRA_REVIEWER_TEMPERATURE",
    )


def verifier_llm():
    """Deterministic LLM for independent solving, answer keys, and final sign-off."""
    return _make_llm(
        "KLYRA_VERIFIER_MODEL",
        role="verifier",
        temp_env_var="KLYRA_VERIFIER_TEMPERATURE",
    )


def coding_llm():
    """LLM for coding-problem creation and revision."""
    return _make_llm(
        "KLYRA_CODING_LLM_MODEL",
        fallback_env_vars=("KLYRA_CREATOR_MODEL",),
        role="coding_creator",
        temp_env_var="KLYRA_CODING_TEMPERATURE",
    )


def coding_reviewer_llm():
    """Low-temperature LLM for coding-problem discrepancy review."""
    return _make_llm(
        "KLYRA_CODING_REVIEWER_MODEL",
        fallback_env_vars=("KLYRA_REVIEWER_MODEL", "KLYRA_VERIFIER_MODEL", "KLYRA_CODING_LLM_MODEL"),
        role="coding_reviewer",
        temp_env_var="KLYRA_CODING_REVIEWER_TEMPERATURE",
    )


def coding_verifier_llm():
    """Deterministic LLM for independent coding test-case validation."""
    return _make_llm(
        "KLYRA_CODING_VERIFIER_MODEL",
        fallback_env_vars=("KLYRA_VERIFIER_MODEL", "KLYRA_CODING_LLM_MODEL"),
        role="coding_verifier",
        temp_env_var="KLYRA_CODING_VERIFIER_TEMPERATURE",
    )


def teaching_creator_llm():
    """LLM for live-session teaching material creation and revision."""
    return _make_llm(
        "KLYRA_TEACHING_MODEL",
        fallback_env_vars=("KLYRA_CREATOR_MODEL",),
        role="teaching_creator",
        temp_env_var="KLYRA_TEACHING_TEMPERATURE",
    )


def formatter_llm():
    """Deterministic LLM for format conversion utility tasks."""
    return _make_llm(
        "KLYRA_FORMATTER_MODEL",
        role="formatter",
        temp_env_var="KLYRA_FORMATTER_TEMPERATURE",
    )



def default_embedder():
    try:
        from google.api_core import client_options

        if not hasattr(client_options.ClientOptions, "headers"):
            setattr(client_options.ClientOptions, "headers", None)
    except Exception:
        pass

    provider = os.environ.get("EMBEDDING_PROVIDER", "default")
    if provider == "openai":
        return {
            "provider": "openai",
            "config": {
                "api_key": os.environ.get("OPENAI_API_KEY"),
                "model": "text-embedding-3-small",
            },
        }

    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY") or ""
    os.environ["CHROMA_GOOGLE_GENAI_API_KEY"] = api_key
    from klyra.tools.vector_store import _GoogleGenAIEmbeddingFunction

    return {
        "provider": "custom",
        "config": {
            "embedding_callable": _GoogleGenAIEmbeddingFunction,
        },
    }
