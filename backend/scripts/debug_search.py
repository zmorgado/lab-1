"""
debug_search.py — one run of pipeline.search, without the server
-----------------------------------------------------------------
Calls the same function POST /api/search calls, with the real GitHub client, the
real LLM service and the semantic code ranker, so it can be stepped through in a debugger. Put a
breakpoint in pipeline.search and launch this file.

Credentials come from the environment or backend/.env, like the service:
GITHUB_TOKEN (or a logged-in 'gh') and GEMINI_API_KEY. Without the Gemini key the
run still works, and the LLM reports llm_not_configured.

Usage (from backend/):
    PYTHONPATH=src uv run python scripts/debug_search.py [snippet_file.py]
"""

import asyncio
import sys
from pathlib import Path

from snippet_search.config import load_settings
from snippet_search.github import GitHubClient
from snippet_search.llm import GeminiClient
from snippet_search.pipeline import search, semantic_rank

# ~~El ejemplo de docs/research/solution-schematics-v2.md.~~ Raw: el '\r\n' de un
# comentario tiene que llegar como texto, no como un salto de linea real
DEFAULT_SNIPPET = r'''
"""Agente base: define el flujo fijo de un turno (Template Method)."""

from abc import ABC, abstractmethod
from typing import ClassVar
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict

from ringr_agents.http import HttpClient, HttpRequest
from ringr_agents.models import ConversationModel, Message, ParserModel
from ringr_agents.turn import ActionStatus, TurnResult


class AgentData(BaseModel):
    """Base de los schemas de agente: salida del parser validada y normalizada.

    Los campos deben ser escalares: cada uno se envía también como header HTTP.
    """

    # extra="ignore": claves inventadas por el LLM nunca llegan a los headers
    # frozen=True: seguro para guardar como último envío y comparar por igualdad
    model_config = ConfigDict(extra="ignore", frozen=True)


class Agent[T: AgentData](ABC):
    """Las subclases solo declaran schema, endpoint y la regla should_act."""

    schema: type[T]
    endpoint: ClassVar[str]

    def __init__(
        self,
        conversation_model: ConversationModel,
        parser_model: ParserModel,
        http_client: HttpClient,
        token: str,
    ) -> None:
        self._conversation_model = conversation_model
        self._parser_model = parser_model
        self._http_client = http_client
        self._token = token
        self._history: list[Message] = []
        # Último envío exitoso: el parser lee toda la conversación y repite datos
        self._last_sent: T | None = None

    def handle_turn(self, user_message: str) -> TurnResult[T]:
        self._history.append(Message(role="user", content=user_message))

        reply = self._conversation_model.answer_user(self._history)
        self._history.append(Message(role="assistant", content=reply))

        data = self.schema.model_validate(self._parser_model.parse_data(self._history))

        return TurnResult(reply=reply, data=data, action=self._execute_action(data))

    def _execute_action(self, data: T) -> ActionStatus:
        if not self.should_act(data):
            return ActionStatus.SKIPPED

        # Igualdad del schema normalizado: "150" y 150 son el mismo compromiso
        if data == self._last_sent:
            return ActionStatus.DUPLICATE

        response = self._http_client.send(self._build_request(data))
        if response.status_code != 200:
            # No se marca como enviado: el próximo turno puede reintentar
            return ActionStatus.FAILED

        self._last_sent = data
        return ActionStatus.SENT

    def _build_request(self, data: T) -> HttpRequest:
        # Body y headers salen del mismo schema normalizado: nunca pueden divergir
        body = data.model_dump(mode="json")
        # quote: evita inyección de headers (\r\n) y caracteres no ASCII. Agrega igualmente una complejidad dado que el receptor deberia usar unquote
        data_headers = {key: quote(str(value), safe="") for key, value in body.items()}
        return HttpRequest(
            method="POST",
            url=self.endpoint,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                **data_headers,
            },
            body=body,
        )

    @abstractmethod
    def should_act(self, data: T) -> bool:
        """Regla de negocio: decide si los datos habilitan la acción externa."""

'''

async def main(source: str) -> None:
    settings = load_settings()
    if not settings.gemini_api_key:
        print("GEMINI_API_KEY is not set: the run goes on with grep tags only.\n")

    async with GitHubClient(settings) as github, GeminiClient(settings) as llm:
        outcome = await search(github, source, "python", llm=llm, rank=semantic_rank)

    for run in outcome.queries:
        print(f"query:    [{run.kind}] {run.query.q}" + (f"  ({run.error})" if run.error else ""))
    print(
        f"llm:      {[(t.text, t.kind, t.source) for t in outcome.llm_tags.tags] if outcome.llm_tags else outcome.llm_error}"
    )
    print(f"snippet:  {outcome.snippet}")
    print(f"anchors:  {list(outcome.anchors)}")
    print(f"rejected: {outcome.rejected}")
    for skipped in outcome.skipped:
        print(f"skipped:  {skipped.repo}/{skipped.path}: {skipped.reason}")
    print(f"private:  {outcome.private_excluded} excluded")

    print(f"\n{len(outcome.results)} results, out of {len(outcome.candidates)} scored:")
    for result in outcome.results:
        first, *others = result.locations
        also = f"  (+{len(others)} repos)" if others else ""
        print(
            f"  #{result.rank} {result.score:.3f}  {first.repo}/{first.path}"
            f":{result.start_line}-{result.end_line}  {result.name}{also}"
            f"  queries={[query.kind for query in result.queries]}"
        )
        # El link al subarbol, para abrirlo en el navegador
        if first.html_url:
            print(f"      {first.html_url}#L{result.start_line}-L{result.end_line}")


if __name__ == "__main__":
    snippet = Path(sys.argv[1]).read_text(encoding="utf-8") if len(sys.argv) > 1 else DEFAULT_SNIPPET
    asyncio.run(main(snippet))
