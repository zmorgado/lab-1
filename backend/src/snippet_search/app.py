"""Aplicacion FastAPI del proxy (#3).

Los endpoints del proxy son un pass-through fino: reciben una query ya armada,
le pegan la credencial y devuelven lo que contesto GitHub, sin reformatear
resultados (eso es #8). Lo unico que agregan son los headers de rate limit, que
son la unica senal de cuanto queda del presupuesto compartido.

/api/search es el endpoint general: recibe el snippet y le pasa el trabajo al
pipeline (pipeline.py), que encadena las etapas. Las etapas no son endpoints.
/api/search/preview es el paso anterior del usuario: los tags que va a usar la
busqueda, para confirmarlos (#38). /api/search/explain va despues: que aporta
cada resultado (#43).

Tambien expone el servicio de tags por LLM (#7), que no tiene nada que ver con
GitHub: recibe un snippet y devuelve las cinco categorias de tags.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from typing import Annotated, Any, AsyncGenerator

from fastapi import Depends, FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from .ast_grep_tags import extract_tags, looks_like_other_language
from .config import Settings, load_settings
from .github import ERROR_QUERY_INVALID, GitHubClient, GitHubError, RateLimit
from .llm import (
    ERROR_EMPTY_SOURCE,
    ERROR_LLM_NOT_CONFIGURED,
    ERROR_LLM_QUOTA,
    ERROR_LLM_UNAVAILABLE,
    GeminiClient,
    LlmError,
)
from .models import (
    ExplainRequest,
    ExplainResponse,
    PreviewRequest,
    PreviewResponse,
    SearchRequest,
    SearchResponse,
    TagsRequest,
    TagsResponse,
)
from .pipeline import (
    ERROR_UNSUPPORTED_LANGUAGE,
    Ranker,
    SearchError,
    ensure_supported_language,
    extract_seed_tags,
    preview,
    search,
    semantic_rank,
)

# 'owner/name', el formato que devuelve search/code en repository.full_name
REPO_PATTERN = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")

# El frontend corre en el dev server de Vite
DEV_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")


LLM_STATUS_CODES: dict[str, int] = {
    ERROR_EMPTY_SOURCE: 422,
    ERROR_LLM_QUOTA: 429,
    ERROR_LLM_UNAVAILABLE: 503,
    ERROR_LLM_NOT_CONFIGURED: 503,
}


def _from_state(request: Request, attr: str, label: str) -> Any:
    """Dependencia compartida del lifespan (GitHub y Gemini)."""
    instance = getattr(request.app.state, attr, None)
    if instance is None:
        # Pasa si se instancia TestClient sin el 'with': el lifespan no corrio y
        # el AttributeError pelado de Starlette no dice por que
        raise RuntimeError(
            f"The {label} is not initialised: the app was used without its "
            "lifespan. With TestClient, use it as a context manager "
            "('with TestClient(app) as client')."
        )
    return instance


def github_client(request: Request) -> GitHubClient:
    """El cliente compartido que armo el lifespan."""
    return _from_state(request, "github", "GitHub client")


def llm_client(request: Request) -> GeminiClient:
    """El cliente de Gemini compartido que armo el lifespan."""
    return _from_state(request, "llm", "Gemini client")


# A nivel de modulo y no adentro de create_app: con 'from __future__ import
# annotations' las anotaciones son strings, y FastAPI las resuelve contra los
# globals del modulo. Una funcion anidada no esta ahi, asi que el parametro
# terminaria tratado como query param en vez de como dependencia.
GitHubDep = Annotated[GitHubClient, Depends(github_client)]
LlmDep = Annotated[GeminiClient, Depends(llm_client)]


def _llm_error_response(error: LlmError, *, fallback: str | None = None) -> JSONResponse:
    status = LLM_STATUS_CODES.get(error.code, 502)
    content = {**error.body, "fallback": fallback} if fallback else error.body
    headers = {"Retry-After": str(error.retry_after)} if error.retry_after is not None else None
    return JSONResponse(status_code=status, content=content, headers=headers)


def create_app(settings: Settings | None = None, rank: Ranker = semantic_rank) -> FastAPI:
    """Arma la app. Recibe Settings ya resueltos para que los tests no toquen el
    entorno, y el Ranker para que no carguen el modelo de embeddings."""
    resolved = settings if settings is not None else load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        # Un solo cliente para todo el proceso: comparte el pool de conexiones
        async with GitHubClient(resolved) as github, GeminiClient(resolved) as llm:
            app.state.github = github
            app.state.llm = llm
            yield

    app = FastAPI(
        title="LAB #1 code-search proxy",
        description="Authenticated proxy for GitHub code search and file fetching.",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(DEV_ORIGINS),
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
        # El frontend necesita poder leer el rate limit, y los headers que no son
        # 'simple' quedan ocultos a menos que se expongan explicitamente
        expose_headers=[
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "X-RateLimit-Reset",
            "X-RateLimit-Used",
            "X-RateLimit-Resource",
            "Retry-After",
        ],
    )

    @app.exception_handler(GitHubError)
    async def handle_github_error(_: Request, error: GitHubError) -> Response:
        # El status se conserva, pero el body de GitHub no: el cliente recibe el
        # code estable y una copy nuestra (#9)
        return JSONResponse(
            status_code=error.status_code,
            content=error.as_body,
            headers=_rate_limit_headers(error.rate_limit),
        )

    @app.exception_handler(LlmError)
    async def handle_llm_error(_: Request, error: LlmError) -> Response:
        return _llm_error_response(error)

    @app.exception_handler(SearchError)
    async def handle_search_error(_: Request, error: SearchError) -> Response:
        return JSONResponse(status_code=error.status_code, content=error.body)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/search/code")
    async def search_code(
        github: GitHubDep,
        q: Annotated[str, Query(min_length=1, description="GitHub search query")],
        per_page: Annotated[int | None, Query(ge=1, le=100)] = None,
        page: Annotated[int | None, Query(ge=1)] = None,
    ) -> Response:
        if not q.strip():
            return _invalid("q cannot be empty")

        result = await github.search_code(q=q, per_page=per_page, page=page)
        return JSONResponse(
            content=result.body, headers=_rate_limit_headers(result.rate_limit)
        )

    @app.post("/api/search")
    async def run_search(
        github: GitHubDep, llm: LlmDep, payload: SearchRequest, response: Response
    ) -> SearchResponse:
        outcome = await search(
            github,
            payload.source,
            payload.language,
            llm=llm,
            rank=rank,
            max_results=payload.max_results,
            tags=payload.selected_tags(),
        )
        # Los headers van por el Response inyectado: asi el body sale validado
        # contra SearchResponse y queda tipado en /openapi.json (#35)
        response.headers.update(_rate_limit_headers(outcome.rate_limit))
        return SearchResponse.model_validate(outcome)

    @app.post("/api/search/preview")
    async def preview_search(llm: LlmDep, payload: PreviewRequest) -> PreviewResponse:
        # Un paso del usuario y no una etapa: ve los tags antes de gastar
        # presupuesto de GitHub (#38)
        plan = await preview(
            payload.source, payload.language, llm=llm, tags=payload.selected_tags()
        )
        return PreviewResponse.model_validate(plan)

    @app.post("/api/search/explain")
    async def explain_results(llm: LlmDep, payload: ExplainRequest) -> ExplainResponse:
        # No es un paso del usuario, pero va aparte de /api/search: asi los
        # resultados no esperan al modelo y una falla del modelo no tira la busqueda
        notes = await llm.explain_results(payload.source, payload.items())
        return ExplainResponse.from_notes(notes)

    @app.post("/api/tags", response_model=TagsResponse)
    async def extract_tags_route(llm: LlmDep, payload: TagsRequest) -> TagsResponse | Response:
        if payload.language is not None:
            normalized = ensure_supported_language(payload.language)
            tiers = extract_seed_tags(payload.source, normalized)
        elif not looks_like_other_language(payload.source, "python"):
            tiers = extract_tags(payload.source, "python")
        elif not looks_like_other_language(payload.source, "typescript"):
            tiers = extract_tags(payload.source, "typescript")
        else:
            raise SearchError(
                "The snippet does not appear to be written in Python or TypeScript. "
                "Only Python ('python') and TypeScript ('typescript') snippets are supported.",
                ERROR_UNSUPPORTED_LANGUAGE,
            )
        try:
            result = await llm.extract_tags(
                payload.source, language=payload.language, tiers=tiers
            )
        except LlmError as error:
            # Solo /api/tags informa fallback al grep (#7), salvo snippet vacio
            fallback = None if error.code == ERROR_EMPTY_SOURCE else "grep"
            return _llm_error_response(error, fallback=fallback)
        if result.language:
            ensure_supported_language(result.language)
        return TagsResponse.model_validate(result)

    @app.get("/api/contents", response_class=PlainTextResponse)
    async def get_file_contents(
        github: GitHubDep,
        repo: Annotated[str, Query(description="'owner/name', as in repository.full_name")],
        path: Annotated[str, Query(description="Path of the file inside the repository")],
        ref: Annotated[str, Query(description="Branch, tag or commit sha")],
    ) -> Response:
        # El path viaja como query param, no en la ruta, asi que las barras de un
        # path anidado no pelean con el ruteo
        if not REPO_PATTERN.match(repo):
            return _invalid("repo must have the form 'owner/name'")

        if not path.strip() or ".." in path.split("/"):
            return _invalid("path is not a valid path inside the repository")

        if not ref.strip():
            return _invalid("ref cannot be empty")

        result = await github.get_file_contents(repo=repo, path=path.lstrip("/"), ref=ref)
        return PlainTextResponse(
            content=result.body,
            headers=_rate_limit_headers(result.rate_limit),
        )

    return app


def _invalid(message: str) -> JSONResponse:
    """422, el mismo status que usa FastAPI para un query param invalido."""
    return JSONResponse(
        status_code=422, content={"code": ERROR_QUERY_INVALID, "message": message}
    )


def _rate_limit_headers(rate_limit: RateLimit | None) -> dict[str, str]:
    """Los X-RateLimit-* de GitHub, listos para reenviar.

    Se reenvian en vez de meterlos en el body para que la respuesta de busqueda
    siga siendo la de GitHub sin tocar.
    """
    if rate_limit is None:
        return {}

    values: dict[str, Any] = {
        "X-RateLimit-Limit": rate_limit.limit,
        "X-RateLimit-Remaining": rate_limit.remaining,
        "X-RateLimit-Reset": rate_limit.reset,
        "X-RateLimit-Used": rate_limit.used,
        "X-RateLimit-Resource": rate_limit.resource,
        "Retry-After": rate_limit.retry_after,
    }

    return {name: str(value) for name, value in values.items() if value is not None}
