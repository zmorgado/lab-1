"""Modulo profundo para las operaciones LLM con Gemini (#7, #43).

Expone una unica interfaz de dominio (`GeminiClient`, `TagExtractor`, `LlmError`
y los tipos de tags/explicaciones), ocultando prompts, schemas JSON y transporte.
"""

from ._client import (
    ERROR_EMPTY_SOURCE,
    ERROR_LLM_AUTH,
    ERROR_LLM_FAILED,
    ERROR_LLM_MALFORMED,
    ERROR_LLM_NOT_CONFIGURED,
    ERROR_LLM_QUOTA,
    ERROR_LLM_UNAVAILABLE,
    GEMINI_BASE_URL,
    GEMINI_TIMEOUT_SECONDS,
    MAX_SOURCE_CHARS,
    GeminiClient,
    LlmError,
    TagExtractor,
)
from ._explanations import (
    MAX_CANDIDATE_CHARS,
    MAX_HIGHLIGHTS,
    ExplainItem,
    Explanation,
)
from ._tags import (
    KIND_CONCEPTUAL,
    KIND_PARADIGM,
    KIND_SYNTACTIC,
    KINDS,
    MAX_TAGS_PER_KIND,
    SOURCE_LLM,
    SOURCE_SEED,
    Tag,
    TagSet,
)

__all__ = [
    "ERROR_EMPTY_SOURCE",
    "ERROR_LLM_AUTH",
    "ERROR_LLM_FAILED",
    "ERROR_LLM_MALFORMED",
    "ERROR_LLM_NOT_CONFIGURED",
    "ERROR_LLM_QUOTA",
    "ERROR_LLM_UNAVAILABLE",
    "ExplainItem",
    "Explanation",
    "GEMINI_BASE_URL",
    "GEMINI_TIMEOUT_SECONDS",
    "GeminiClient",
    "KIND_CONCEPTUAL",
    "KIND_PARADIGM",
    "KIND_SYNTACTIC",
    "KINDS",
    "LlmError",
    "MAX_CANDIDATE_CHARS",
    "MAX_HIGHLIGHTS",
    "MAX_SOURCE_CHARS",
    "MAX_TAGS_PER_KIND",
    "SOURCE_LLM",
    "SOURCE_SEED",
    "Tag",
    "TagExtractor",
    "TagSet",
]
