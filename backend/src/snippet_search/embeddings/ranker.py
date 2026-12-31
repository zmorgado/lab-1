"""Etapa de embeddings (#21, #63): ranker semantico agnostico al modelo.

Por defecto usa `nomic-ai/CodeRankEmbed` via `NomicBertModel` nativo de
`transformers>=5.0.0` (CLS pooling + normalizacion L2, sin `trust_remote_code`).
El modelo, el tope de tokens, el prefijo de query y `trust_remote_code` se
pueden sobreescribir por variables de entorno para correr benchmarks y
comparaciones (por ejemplo `codesage/codesage-small-v2`) sin tocar codigo.

Los imports de `torch` y `transformers` son diferidos para que importar el
paquete y correr `pytest` sigan siendo rapidos y offline.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Final, Literal

logger = logging.getLogger(__name__)

DEFAULT_MODEL: Final = "nomic-ai/CodeRankEmbed"
MODEL_ENV_VAR: Final = "EMBEDDING_MODEL"
MAX_TOKENS_ENV_VAR: Final = "EMBEDDING_MAX_TOKENS"
QUERY_PREFIX_ENV_VAR: Final = "EMBEDDING_QUERY_PREFIX"
TRUST_REMOTE_CODE_ENV_VAR: Final = "EMBEDDING_TRUST_REMOTE_CODE"

# Tope inicial conservador para CPU y RAM hasta el ajuste post-implementacion (#63)
MAX_TOKENS: Final = 1024

Pooling = Literal["cls", "mean"]

_TRUE_VALUES: Final = frozenset({"1", "true", "yes"})
_FALSE_VALUES: Final = frozenset({"0", "false", "no"})


@dataclass(frozen=True)
class ModelProfile:
    """Configuracion de pooling y carga para una familia de encoders."""

    pooling: Pooling
    add_eos_token: bool
    default_query_prefix: str
    trust_remote_code: bool


def profile_for(model_name: str) -> ModelProfile:
    """Devuelve el perfil adecuado segun el identificador del modelo en Hugging Face."""
    lowered = model_name.lower()
    if "coderankembed" in lowered or "nomic" in lowered:
        # transformers>=5 incluye NomicBertModel nativo: evita codigo remoto y einops
        return ModelProfile(
            pooling="cls",
            add_eos_token=False,
            default_query_prefix="",
            trust_remote_code=False,
        )
    if "codesage" in lowered:
        return ModelProfile(
            pooling="mean",
            add_eos_token=True,
            default_query_prefix="",
            trust_remote_code=True,
        )
    return ModelProfile(
        pooling="mean",
        add_eos_token=False,
        default_query_prefix="",
        trust_remote_code=False,
    )


def _resolve_max_tokens(max_tokens: int | None) -> int:
    if max_tokens is not None:
        if max_tokens <= 0:
            raise ValueError(f"max_tokens must be positive, got {max_tokens}")
        return max_tokens
    raw = os.environ.get(MAX_TOKENS_ENV_VAR, "").strip()
    if not raw:
        return MAX_TOKENS
    parsed = int(raw)
    if parsed <= 0:
        raise ValueError(f"{MAX_TOKENS_ENV_VAR} must be positive, got {parsed}")
    return parsed


def _resolve_trust_remote_code(profile: ModelProfile) -> bool:
    raw = os.environ.get(TRUST_REMOTE_CODE_ENV_VAR, "").strip().lower()
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    return profile.trust_remote_code


def _extract_hidden_states(outputs: Any) -> Any:
    if hasattr(outputs, "last_hidden_state"):
        return outputs.last_hidden_state
    return outputs[0]


def _pool(hidden_states: Any, attention_mask: Any, pooling: Pooling, torch_mod: Any) -> Any:
    if pooling == "cls":
        return hidden_states[:, 0]
    mask = attention_mask.unsqueeze(-1).to(hidden_states.dtype)
    summed = (hidden_states * mask).sum(dim=1)
    denom = mask.sum(dim=1).clamp(min=1e-9)
    return summed / denom


class CodeRankerModel:
    """Wrapper liviano alrededor de un tokenizer + encoder de Hugging Face."""

    def __init__(
        self,
        *,
        tokenizer: Any,
        model: Any,
        device: Any,
        max_tokens: int = MAX_TOKENS,
        pooling: Pooling = "cls",
        query_prefix: str = "",
        model_name: str = DEFAULT_MODEL,
    ) -> None:
        self.tokenizer = tokenizer
        self.model = model
        self.device = device
        self.max_tokens = max_tokens
        self.pooling = pooling
        self.query_prefix = query_prefix
        self.model_name = model_name

    def embed(self, text: str, *, is_query: bool = False) -> Any:
        """Embebe un unico texto sin padding y devuelve su vector L2-normalizado."""
        import torch

        prepared = f"{self.query_prefix}{text}" if is_query and self.query_prefix else text
        encoded = self.tokenizer(
            prepared,
            padding=False,
            truncation=True,
            max_length=self.max_tokens,
            return_tensors="pt",
        )
        input_ids = encoded["input_ids"]
        attention_mask = encoded.get("attention_mask")
        if attention_mask is None:
            attention_mask = torch.ones_like(input_ids)

        if input_ids.shape[1] >= self.max_tokens:
            role = "query" if is_query else "candidate"
            logger.warning(
                "Embedding input truncated at max_tokens=%d (role=%s, model=%s)",
                self.max_tokens,
                role,
                self.model_name,
            )

        encoded_on_device = {
            key: value.to(self.device) if hasattr(value, "to") else value
            for key, value in encoded.items()
        }
        attention_mask = attention_mask.to(self.device)

        with torch.no_grad():
            outputs = self.model(**encoded_on_device)
            hidden_states = _extract_hidden_states(outputs)
            pooled = _pool(hidden_states, attention_mask, self.pooling, torch)
            return torch.nn.functional.normalize(pooled, p=2, dim=1)


def load_ranker(
    model_name: str | None = None,
    *,
    max_tokens: int | None = None,
    query_prefix: str | None = None,
    local_files_only: bool = False,
) -> CodeRankerModel:
    """Carga el tokenizer y el encoder configurados (imports diferidos)."""
    import torch
    from transformers import AutoModel, AutoTokenizer

    resolved_name = (model_name or "").strip() or os.environ.get(MODEL_ENV_VAR, "").strip() or DEFAULT_MODEL
    profile = profile_for(resolved_name)
    resolved_max_tokens = _resolve_max_tokens(max_tokens)
    if query_prefix is not None:
        resolved_prefix = query_prefix
    else:
        env_prefix = os.environ.get(QUERY_PREFIX_ENV_VAR)
        resolved_prefix = profile.default_query_prefix if env_prefix is None else env_prefix
    trust_remote_code = _resolve_trust_remote_code(profile)

    tokenizer_kwargs: dict[str, Any] = {
        "trust_remote_code": trust_remote_code,
        "local_files_only": local_files_only,
    }
    if profile.add_eos_token:
        tokenizer_kwargs["add_eos_token"] = True

    tokenizer = AutoTokenizer.from_pretrained(resolved_name, **tokenizer_kwargs)
    hf_model = AutoModel.from_pretrained(
        resolved_name,
        trust_remote_code=trust_remote_code,
        local_files_only=local_files_only,
    )
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    hf_model.to(device)
    hf_model.eval()

    return CodeRankerModel(
        tokenizer=tokenizer,
        model=hf_model,
        device=device,
        max_tokens=resolved_max_tokens,
        pooling=profile.pooling,
        query_prefix=resolved_prefix,
        model_name=resolved_name,
    )


def verify_code_semantics(
    query: str,
    code_snippets: list[str],
    model: Any = None,
    *,
    max_tokens: int | None = None,
) -> list[float]:
    """Calcula la similitud coseno entre un snippet y sus candidatos.

    Codifica la query una sola vez y cada candidato de a uno, sin padding a
    `max_tokens`, para evitar los picos cuadraticos de atencion (#50).
    """
    if not code_snippets:
        return []

    import torch

    active_model = model if model is not None else load_ranker(max_tokens=max_tokens)
    norm_query = active_model.embed(query, is_query=True)

    scores: list[float] = []
    for snippet in code_snippets:
        norm_code = active_model.embed(snippet, is_query=False)
        scores.append(float(torch.mm(norm_query, norm_code.T).item()))

    return scores
