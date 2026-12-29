"""Cliente compartido de Gemini y errores del dominio LLM (#7, #43).

Concentra en un solo lugar las precondiciones (snippet vacio, clave ausente),
el recorte de entrada, el llamado JSON estructurado a Gemini y la traduccion
de fallas de red/HTTP a `LlmError`.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from types import TracebackType
from typing import Any, Final, Protocol

import httpx

from ..ast_grep_tags import Tiers
from ..config import Settings
from . import _explanations, _tags
from ._explanations import ExplainItem, Explanation
from ._tags import TagSet

GEMINI_BASE_URL: Final = "https://generativelanguage.googleapis.com/v1beta"
MAX_SOURCE_CHARS: Final = 20_000
GEMINI_TIMEOUT_SECONDS: Final = 60.0

# Codigos de error estables: el texto del proveedor cambia, estos codigos no.
# Sin status HTTP ni 'fallback' aqui adentro: cada adaptador (FastAPI, MCP)
# decide como presentarlos.
ERROR_EMPTY_SOURCE: Final = "empty_source"
ERROR_LLM_NOT_CONFIGURED: Final = "llm_not_configured"
ERROR_LLM_AUTH: Final = "llm_auth"
ERROR_LLM_QUOTA: Final = "llm_quota_exhausted"
ERROR_LLM_UNAVAILABLE: Final = "llm_unavailable"
ERROR_LLM_MALFORMED: Final = "llm_malformed_response"
ERROR_LLM_FAILED: Final = "llm_request_failed"


class LlmError(RuntimeError):
    """Falla del modulo LLM: entrada invalida, configuracion, red, HTTP o respuesta rota.

    Es el unico tipo de error que sale del modulo: quien llama no toca httpx ni
    JSON de Gemini, y tampoco queda acoplado a status HTTP ni politicas de ruta.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = ERROR_LLM_FAILED,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after

    @property
    def message(self) -> str:
        """Mensaje accionable de la falla, alineado con `GitHubError` y `SearchError`."""
        return str(self)

    @property
    def body(self) -> dict[str, str]:
        """Cuerpo JSON minimo y estable: `code` y `message`, sin `fallback`."""
        return {"code": self.code, "message": self.message}


class TagExtractor(Protocol):
    """Costura minima para consumidores que solo necesitan extraer tags."""

    async def extract_tags(
        self,
        source: str,
        *,
        language: str | None = None,
        tiers: Tiers | None = None,
    ) -> TagSet: ...


class GeminiClient:
    """Cliente async de Gemini para las operaciones del pipeline (#7, #43).

    Se usa como context manager igual que `GitHubClient`, y acepta un
    `httpx.AsyncClient` inyectado para probar con `MockTransport` sin red.
    """

    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=GEMINI_TIMEOUT_SECONDS)

    async def __aenter__(self) -> "GeminiClient":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def extract_tags(
        self,
        source: str,
        *,
        language: str | None = None,
        tiers: Tiers | None = None,
    ) -> TagSet:
        """Saca los tags de un snippet pegado, complementando los `tiers` del AST."""
        clipped = self._prepare_source(source)
        prompt = _tags.build_prompt(clipped, language=language, tiers=tiers)
        data = await self._generate_json(
            _tags.SYSTEM_INSTRUCTION, prompt, _tags.RESPONSE_SCHEMA
        )
        return _tags.parse_tag_set(data, tiers=tiers, fallback_language=language)

    async def explain_results(
        self,
        source: str,
        items: Sequence[ExplainItem],
    ) -> dict[int, Explanation]:
        """Explica que aporta cada resultado rankeado respecto del snippet pegado."""
        clipped = self._prepare_source(source)
        if not items:
            return {}
        prompt, spans = _explanations.build_prompt(clipped, items)
        data = await self._generate_json(
            _explanations.SYSTEM_INSTRUCTION, prompt, _explanations.RESPONSE_SCHEMA
        )
        return _explanations.parse_explanations(data, spans)

    # --- interno ---------------------------------------------------------

    def _prepare_source(self, source: str) -> str:
        """Valida entrada y clave antes de armar prompts o gastar cuota."""
        if not source.strip():
            raise LlmError(
                "Empty source: nothing to analyze.", code=ERROR_EMPTY_SOURCE
            )
        if not self._settings.gemini_api_key:
            raise LlmError(
                "The LLM is not configured: GEMINI_API_KEY is empty.",
                code=ERROR_LLM_NOT_CONFIGURED,
            )
        return source[:MAX_SOURCE_CHARS]

    async def _generate_json(
        self,
        system_instruction: str,
        prompt: str,
        response_schema: dict[str, Any],
    ) -> dict[str, Any]:
        url = f"{GEMINI_BASE_URL}/models/{self._settings.gemini_model}:generateContent"
        headers = {"x-goog-api-key": self._settings.gemini_api_key or ""}
        payload = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                # temperature 0: dos corridas iguales deben dar la misma salida
                "temperature": 0.0,
                "responseMimeType": "application/json",
                "responseSchema": response_schema,
                # Sin thinkingConfig a proposito: thinkingBudget lo rechazan con
                # 400 los modelos 3.x, y el parametro nuevo varia por familia.
            },
        }

        try:
            response = await self._client.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise LlmError(
                f"LLM request failed: {exc}", code=ERROR_LLM_UNAVAILABLE
            ) from exc

        if response.status_code != 200:
            raise LlmError(
                f"Gemini answered HTTP {response.status_code}: {response.text[:200]}",
                code=_error_code(response.status_code),
                retry_after=_retry_after_seconds(response),
            )

        try:
            text = response.json()["candidates"][0]["content"]["parts"][0]["text"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            # Sin `candidates` la causa tipica es un corte por filtro de safety
            # o por maxTokens.
            raise LlmError(
                f"Malformed LLM response: {exc}", code=ERROR_LLM_MALFORMED
            ) from exc

        try:
            data = json.loads(text)
        except ValueError as exc:
            raise LlmError(
                f"LLM returned non-JSON content: {exc}", code=ERROR_LLM_MALFORMED
            ) from exc

        if not isinstance(data, dict):
            raise LlmError(
                "LLM returned JSON that is not an object.", code=ERROR_LLM_MALFORMED
            )
        return data


def _retry_after_seconds(response: httpx.Response) -> int | None:
    """El `Retry-After` en segundos, o None si no vino o no es un numero."""
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _error_code(status: int) -> str:
    """El codigo estable que le corresponde a un status HTTP de Gemini."""
    if status in (401, 403):
        return ERROR_LLM_AUTH
    if status == 429:
        return ERROR_LLM_QUOTA
    if status >= 500:
        return ERROR_LLM_UNAVAILABLE
    return ERROR_LLM_FAILED
