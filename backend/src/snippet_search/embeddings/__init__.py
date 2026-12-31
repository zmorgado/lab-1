"""Etapa de embeddings (#21, #63): embebe el snippet y los candidatos con el
ranker semantico configurado (`nomic-ai/CodeRankEmbed` por defecto) y los
puntua por similitud coseno.
"""

from .ranker import (
    DEFAULT_MODEL,
    MAX_TOKENS,
    MODEL_ENV_VAR,
    CodeRankerModel,
    load_ranker,
    verify_code_semantics,
)

__all__ = [
    "DEFAULT_MODEL",
    "MAX_TOKENS",
    "MODEL_ENV_VAR",
    "CodeRankerModel",
    "load_ranker",
    "verify_code_semantics",
]
