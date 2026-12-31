"""Orquestacion del pipeline de busqueda.

Las etapas son modulos sueltos que no se conocen entre si; este modulo las
encadena para que el endpoint quede fino. Hoy corre todo: tags del AST (#4) y
del LLM (#7), una query de search/code por tipo de tag (#19), los archivos de
cada resultado (#3), el AST (#20), los embeddings (#21) y la lista de
resultados (#8).

Las etapas 1 y 2 tambien corren solas, en `prepare_search()` (sincrona, sin
Gemini ni GitHub) y `preview()` (con Gemini): el usuario ve el pool de tags,
elige y suma los suyos, y la busqueda corre con los que confirmo, sin volver a
llamar al LLM (#38, #22). Las etapas 4 y 5 tambien corren solas en
`rank_candidates()`. Faltan los filtros (#19).
"""

from __future__ import annotations

import asyncio
import functools
import textwrap
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from .ast_subtrees import SnippetShape, Subtree, UnparseableSource, analyze_snippet, isolate
from .github import GitHubClient, GitHubError, RateLimit, RawGitHubClient
from .ast_grep_tags import (
    SUPPORTED_LANGUAGES,
    Tiers,
    extract_tags,
    looks_like_other_language,
)
from .llm import ERROR_EMPTY_SOURCE, KINDS, LlmError, TagExtractor, TagSet
from .query import SearchQuery, build_query
from .tag_selection import QUERY_TIERS, PoolTag, select
from .results import (
    DEFAULT_MAX_RESULTS,
    Candidate,
    Location,
    MergedFile,
    Result,
    merge_files,
    to_results,
    without_private,
)

# Codigos estables, como los de #7: en los dos casos no se llega a buscar
ERROR_NOTHING_TO_SEARCH: Final = "nothing_to_search"
ERROR_UNSUPPORTED_LANGUAGE: Final = "unsupported_language"
# Un tag confirmado vacio, de un tipo que no existe o que romperia 'q' (#38)
ERROR_INVALID_TAG: Final = "invalid_tag"

# Un tag que escribe el usuario: mas largo no es un tag, y siempre entra solo en una query
MAX_TAG_LENGTH: Final = 100

# Archivos de search/code que se bajan y parsean: cada uno es un request a contents
MAX_CANDIDATE_FILES: Final = 20
# Techo K de subarboles que llegan al ranker semantico (#18, #50, #63)
MAX_EMBEDDED_SUBTREES: Final = 50
# Default mas chico para MCP: protege la ventana de contexto del agente cliente
MCP_DEFAULT_MAX_RESULTS: Final = 5

# Los tipos que puede traer un tag confirmado: los del LLM y el de los tiers
TAG_KINDS: Final[tuple[str, ...]] = (*KINDS, QUERY_TIERS)

_RANKER_LOCK = threading.Lock()

# Puntua el snippet contra cada candidato: un coseno por candidato, en orden
Ranker = Callable[[str, list[str]], list[float]]


class RawFetcher(Protocol):
    """Costura minima para bajar codigo publico sin token (raw.githubusercontent.com)."""

    async def get_file_contents(self, repo: str, path: str, ref: str) -> str: ...


class SearchError(Exception):
    """El pedido no se puede buscar. Lleva status y body como LlmError."""

    status_code = 422

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code

    @property
    def message(self) -> str:
        """Mensaje accionable de la falla, alineado con `LlmError` y `GitHubError`."""
        return str(self)

    @property
    def body(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class SelectedTag:
    """Un tag que entra a las queries, con la que alimenta."""

    text: str
    kind: str


@dataclass(frozen=True)
class PlannedQuery:
    """Una query planificada para un tipo de tag, con lo que entro y lo descartado."""

    kind: str
    tags: tuple[str, ...]
    dropped: tuple[str, ...]
    q: str | None


@dataclass(frozen=True)
class QueryPlan:
    """Las etapas 1 y 2: las queries que va a correr la busqueda y las anclas
    del AST, antes de gastar presupuesto de GitHub."""

    tiers: Tiers
    selected: tuple[SelectedTag, ...]
    search_queries: tuple[tuple[str, SearchQuery], ...]
    # Las anclas del criterio B: APIs y estructuras del AST, y los tags que no
    # salen de el (los del LLM, o los confirmados)
    anchors: tuple[str, ...]
    # Vacio si los tags ya vienen confirmados: el cliente tiene el pool
    pool: tuple[PoolTag, ...] = ()
    llm_tags: TagSet | None = None
    llm_error: str | None = None

    @property
    def queries(self) -> tuple[PlannedQuery, ...]:
        """Las queries por tipo en orden, incluyendo los tags seleccionados que no entraron."""
        built = dict(self.search_queries)
        kinds = [kind for kind in TAG_KINDS if any(t.kind == kind for t in self.selected)]
        return tuple(self._planned_query(kind, built.get(kind)) for kind in kinds)

    def planned_queries(self) -> tuple[PlannedQuery, ...]:
        return self.queries

    @property
    def is_fallback(self) -> bool:
        return self.tiers.is_fallback

    @property
    def llm(self) -> dict[str, str | None]:
        return {"error": self.llm_error}

    def query_text(self) -> dict[str, str]:
        """Mapa `{kind: q}` listo para pasar a `rank_candidates`."""
        return {kind: query.q for kind, query in self.search_queries}

    def _planned_query(self, kind: str, query: SearchQuery | None) -> PlannedQuery:
        fitted = query.tags if query else ()
        dropped = tuple(t.text for t in self.selected if t.kind == kind and t.text not in fitted)
        return PlannedQuery(kind=kind, tags=fitted, dropped=dropped, q=query.q if query else None)


@dataclass(frozen=True)
class Skipped:
    repo: str
    path: str
    reason: str


@dataclass(frozen=True)
class CandidateFile:
    """Un archivo publico candidato antes de aislar sus subarboles AST.

    Acepta `code` inline o `(locations, ref)` para descargarlo sin credenciales
    desde raw.githubusercontent.com.
    """

    sha: str
    locations: tuple[Location, ...]
    queries: tuple[str, ...] = ()
    ref: str | None = None
    code: str | None = None

    @classmethod
    def from_location(
        cls,
        repo: str,
        path: str,
        *,
        ref: str | None = None,
        sha: str | None = None,
        html_url: str | None = None,
        queries: Sequence[str] = (),
        code: str | None = None,
    ) -> "CandidateFile":
        return cls(
            sha=sha or f"{repo}/{path}",
            locations=(Location(repo, path, html_url),),
            queries=tuple(queries),
            ref=ref,
            code=code,
        )


@dataclass(frozen=True)
class IngestedHits:
    """Candidatos publicos deduplicados por `sha` y conteo de privados excluidos."""

    files: tuple[CandidateFile, ...] = ()
    private_excluded: int = 0


@dataclass(frozen=True)
class RankOutcome:
    """Salida de las etapas 4 y 5 (AST + embeddings), compartida por Web y MCP."""

    snippet: SnippetShape
    results: tuple[Result, ...] = ()
    candidates: tuple[Candidate, ...] = ()
    skipped: tuple[Skipped, ...] = ()
    rejected: dict[str, int] = field(default_factory=dict)
    private_excluded: int = 0

    @property
    def hint(self) -> str | None:
        """Guia accionable cuando no sobrevive ningun subarbol; None si hay resultados."""
        if self.results:
            return None
        total_rejected = sum(self.rejected.values())
        if total_rejected == 0 and not self.skipped:
            if self.private_excluded > 0:
                return (
                    "All candidate hits came from private repositories and were excluded. "
                    "Broaden your tags toward public standard-library or open-source terms "
                    "instead of internal names."
                )
            return (
                "No public candidate files were provided. If GitHub code search returned "
                "zero hits, broaden your 'conceptual' or 'paradigm' tags instead of "
                "repeating the same query."
            )
        if total_rejected == 0 and self.skipped:
            return (
                "Every candidate file was skipped before AST ranking (see 'skipped' for "
                "missing refs, syntax errors, or download failures). Pass hits with a "
                "commit 'url'/'ref' or inline 'code', and do not retry identical broken files."
            )
        rej_a = self.rejected.get("A", 0)
        rej_c = self.rejected.get("C", 0)
        rej_b = self.rejected.get("B", 0)
        rej_len = self.rejected.get("length", 0)
        if rej_b > 0 and rej_b >= max(rej_a, rej_c, rej_len):
            return (
                "Candidate files parsed, but subtrees were filtered out by Criterion B "
                "(no matching anchors; see 'rejected'). Forward 'anchors' from "
                "'prepare_search' or broaden tags with alternative API/concept terms "
                "rather than repeating the same query."
            )
        if rej_len > 0 and rej_len >= max(rej_a, rej_c):
            return (
                "Candidate files parsed, but subtrees fell outside the 0.25x-4.0x "
                "non-blank line ratio or exceeded the 80-line hard cap "
                "(MAX_SUBTREE_LINES; see 'rejected'). Pass a complete "
                "function or class body within that size range, and do not retry "
                "the exact same query."
            )
        return (
            "Candidate files parsed, but no complete non-stub Python or TypeScript functions "
            "or classes matched the snippet's construct category (see 'rejected'). Do not retry "
            "identical queries blindly; adjust tags toward concrete implementations or "
            "proceed without external references."
        )


@dataclass(frozen=True)
class QueryRun:
    """Una query de search/code: el tipo de tag que la armo, y lo que devolvio
    GitHub o el motivo por el que fallo."""

    kind: str
    query: SearchQuery
    # El body de search/code sin tocar: reformatearlo es #8
    body: Any = None
    error: str | None = None

    @property
    def tags(self) -> tuple[str, ...]:
        return self.query.tags

    @property
    def q(self) -> str:
        return self.query.q


@dataclass(frozen=True)
class SearchOutcome:
    tiers: Tiers
    queries: tuple[QueryRun, ...]
    rate_limit: RateLimit | None
    snippet: SnippetShape
    llm_tags: TagSet | None
    llm_error: str | None
    anchors: tuple[str, ...]
    # Lo que ve el usuario (#8)
    results: tuple[Result, ...] = ()
    # Los subarboles con score, sin ordenar ni cortar: para debuggear
    candidates: tuple[Candidate, ...] = ()
    skipped: tuple[Skipped, ...] = ()
    # Contenidos que solo estaban en repos privados: se cuentan, no se nombran
    private_excluded: int = 0
    rejected: dict[str, int] = field(default_factory=dict)

    @property
    def llm(self) -> dict[str, Any]:
        return {
            "tags": self.llm_tags.tags if self.llm_tags else None,
            "error": self.llm_error,
        }

    @property
    def github(self) -> dict[str, Any]:
        # Las respuestas crudas de search/code, sin los items privados
        return {r.kind: without_private(r.body) for r in self.queries}


def prepare_search(
    source: str,
    language: str = "python",
    *,
    llm_tags: TagSet | Sequence[SelectedTag] | None = None,
    tags: Sequence[SelectedTag] | None = None,
) -> QueryPlan:
    """Etapas 1 y 2 sin depender de GeminiClient ni de GitHubClient.

    - Sin `llm_tags` ni `tags`: extrae Seed Tags del AST (con regex de fallback)
      y arma el Tag Pool y la query `tiers` base.
    - Con `llm_tags`: normaliza los tags propuestos por el LLM del cliente contra
      los Seed Tags, arma el Tag Pool ponderado y una query por tipo.
    - Con `tags`: valida los tags confirmados y rearma las queries sin pool.
    """
    if llm_tags is not None and tags is not None:
        raise SearchError(
            "Cannot combine 'llm_tags' and confirmed 'tags' in the same call. "
            "Pass 'llm_tags' to merge semantic tags with AST seed tags into a pool, "
            "or pass 'tags' alone to build queries from final confirmed tags.",
            ERROR_INVALID_TAG,
        )
    if tags is not None:
        return _confirmed_plan(source, language, tags)

    normalized = ensure_supported_language(language)
    tiers = extract_seed_tags(source, normalized)
    tag_set = _coerce_llm_tags(llm_tags, tiers, normalized)
    return _plan_from_tiers(tiers, normalized, llm_tags=tag_set)


async def preview(
    source: str,
    language: str = "python",
    *,
    llm: TagExtractor | None = None,
    tags: Sequence[SelectedTag] | None = None,
) -> QueryPlan:
    """Las etapas 1 y 2 solas: el pool de tags y las queries que correria
    `search()`, sin tocar GitHub (#38).

    Con `tags` no llama al LLM: rearma las queries con esos, para que el
    usuario vea que entra mientras edita (#22).
    """
    if tags is not None:
        return prepare_search(source, language, tags=tags)
    normalized = ensure_supported_language(language)

    # TAGS: PART 1 (deterministic AST seed extraction, regex as fallback)
    tiers = extract_seed_tags(source, normalized)

    # TAGS: PART 2 (LLM semantic expansion; language=None para que el modelo infiera el real)
    llm_tags, llm_error = await _llm_tags(llm, source, None, tiers)
    return _plan_from_tiers(tiers, normalized, llm_tags=llm_tags, llm_error=llm_error)


def warmup_ranker() -> None:
    """Precarga el ranker semantico en memoria (util al arrancar el servidor MCP)."""
    _ranker()


def semantic_rank(query: str, snippets: list[str]) -> list[float]:
    """El Ranker real: encoder cacheado una sola vez por proceso."""
    from .embeddings.ranker import verify_code_semantics

    return verify_code_semantics(query, snippets, model=_ranker())


def _ranker() -> Any:
    """Devuelve el ranker cacheado sin permitir dos cargas simultaneas."""
    with _RANKER_LOCK:
        return _load_ranker()


@functools.cache
def _load_ranker() -> Any:
    # Import diferido: torch tarda en cargar y los tests no lo necesitan
    from .embeddings.ranker import load_ranker

    return load_ranker()


def ingest_hits(hits: Any, *, limit: int = MAX_CANDIDATE_FILES) -> IngestedHits:
    """Unifica resultados de `search/code`, `gh search code --json` o GitHub MCP.

    Deduplica por `sha`, excluye repositorios privados/internos, ordena primero
    los archivos encontrados por mas queries y extrae el `ref` de descarga.
    """
    if isinstance(hits, IngestedHits):
        return IngestedHits(hits.files[:limit], hits.private_excluded)

    merged, private_excluded = merge_files(_as_query_batches(hits), limit)
    files = tuple(
        CandidateFile(
            sha=file.sha,
            locations=file.locations,
            queries=file.queries,
            ref=file.ref,
            code=file.code,
        )
        for file in merged
    )
    return IngestedHits(files=files, private_excluded=private_excluded)


async def rank_candidates(
    source: str,
    files: Sequence[CandidateFile | Mapping[str, Any]] | Mapping[str, Any] | IngestedHits,
    *,
    language: str = "python",
    anchors: Sequence[str] = (),
    query_text: Mapping[str, str] = {},
    raw_client: RawFetcher | None = None,
    rank: Ranker = semantic_rank,
    max_results: int = DEFAULT_MAX_RESULTS,
) -> RankOutcome:
    """Etapas 4 y 5 (AST + embeddings) sin depender de GitHubClient ni de tokens.

    Acepta `CandidateFile`, `IngestedHits` o resultados crudos de GitHub (`search/code`,
    `gh search code --json` o MCP). Descarga los candidatos faltantes en serie desde
    raw.githubusercontent.com cuando traen `ref`, aisla subarboles con tree-sitter
    y los rankea con embeddings en un thread aparte.
    """
    if not source.strip():
        raise SearchError(
            "The target snippet is empty. Provide non-empty Python or TypeScript "
            "source code in 'source' before ranking candidates.",
            ERROR_EMPTY_SOURCE,
        )
    normalized = ensure_supported_language(language)
    if looks_like_other_language(source, normalized):
        label = _language_label(normalized)
        raise SearchError(
            f"The snippet does not appear to be written in {label}. "
            "Only Python ('python') and TypeScript ('typescript') snippets are supported.",
            ERROR_UNSUPPORTED_LANGUAGE,
        )
    if (
        isinstance(files, Sequence)
        and not isinstance(files, (str, bytes))
        and all(isinstance(f, CandidateFile) for f in files)
    ):
        candidate_files: Sequence[CandidateFile] = files
        private_excluded = 0
    else:
        ingested = ingest_hits(files)
        candidate_files = ingested.files
        private_excluded = ingested.private_excluded

    snippet = analyze_snippet(source, language=normalized)
    fetched = await _resolve_candidates(candidate_files, raw_client)
    found, skipped, rejected = _isolate_files(
        fetched, snippet, tuple(anchors), language=normalized
    )

    # Sobre el techo pasan primero los de archivos que encontraron mas queries,
    # despues los que matchearon mas anclas; a igualdad, el orden recibido
    found.sort(key=lambda pair: (len(pair[0].queries), len(pair[1].anchors)), reverse=True)
    rejected["budget"] = max(0, len(found) - MAX_EMBEDDED_SUBTREES)
    candidates = await _rank(rank, source, found[:MAX_EMBEDDED_SUBTREES])
    results = to_results(candidates, query_text, max_results)

    return RankOutcome(
        snippet=snippet,
        results=results,
        candidates=candidates,
        skipped=tuple(skipped),
        rejected=rejected,
        private_excluded=private_excluded,
    )


async def search(
    github: GitHubClient,
    source: str,
    language: str,
    *,
    llm: TagExtractor | None = None,
    rank: Ranker = semantic_rank,
    max_results: int = DEFAULT_MAX_RESULTS,
    tags: Sequence[SelectedTag] | None = None,
) -> SearchOutcome:
    """Del snippet pegado a los resultados (#8): subarboles de GitHub ordenados
    por coseno, hasta `max_results`.

    Con `tags`, los que el usuario confirmo en el preview, la busqueda corre
    sobre esos y no vuelve a llamar al LLM (#38).
    """
    normalized = ensure_supported_language(language)
    plan = await preview(source, normalized, llm=llm, tags=tags)
    tiers, queries, anchors = plan.tiers, plan.search_queries, plan.anchors

    runs, rate_limit = await _run_queries(github, list(queries))
    files, private_excluded = merge_files(
        [(run.kind, run.body) for run in runs], MAX_CANDIDATE_FILES
    )

    # En serie a proposito, como las queries: GitHub pide no mandarle requests
    # concurrentes, para no pisar el limite secundario
    candidate_files: list[CandidateFile] = []
    fetch_skipped: list[Skipped] = []
    for file in files:
        merged, code, reason = await _fetch(github, file)
        if code is not None:
            candidate_files.append(
                CandidateFile(
                    sha=merged.sha,
                    locations=merged.locations,
                    queries=merged.queries,
                    code=code,
                )
            )
        elif reason is not None:
            first = merged.locations[0]
            fetch_skipped.append(Skipped(first.repo, first.path, reason))

    ranked = await rank_candidates(
        source,
        candidate_files,
        language=normalized,
        anchors=anchors,
        query_text={run.kind: run.query.q for run in runs},
        rank=rank,
        max_results=max_results,
    )

    return SearchOutcome(
        tiers=tiers,
        queries=tuple(runs),
        rate_limit=rate_limit,
        snippet=ranked.snippet,
        llm_tags=plan.llm_tags,
        llm_error=plan.llm_error,
        anchors=anchors,
        results=ranked.results,
        candidates=ranked.candidates,
        skipped=(*fetch_skipped, *ranked.skipped),
        private_excluded=private_excluded,
        rejected=ranked.rejected,
    )


def _isolate_files(
    fetched: list[tuple[MergedFile, str | None, str | None]],
    snippet: SnippetShape,
    anchors: tuple[str, ...],
    *,
    language: str = "python",
) -> tuple[list[tuple[MergedFile, Subtree]], list[Skipped], dict[str, int]]:
    """Corre el AST sobre cada archivo. Uno que no se trajo o no parsea se
    saltea con su motivo, sin cortar la corrida."""
    found: list[tuple[MergedFile, Subtree]] = []
    skipped: list[Skipped] = []
    rejected = {"A": 0, "C": 0, "B": 0, "length": 0, "budget": 0}

    for file, code, reason in fetched:
        if code is not None:
            path = file.locations[0].path if file.locations else None
            try:
                isolation = isolate(code, snippet, anchors, language=language, path=path)
            except UnparseableSource as error:
                reason = str(error)
            else:
                found.extend((file, subtree) for subtree in isolation.subtrees)
                for criterion, count in isolation.rejected.items():
                    rejected[criterion] += count
        if reason is not None:
            first = file.locations[0]
            skipped.append(Skipped(first.repo, first.path, reason))

    return found, skipped, rejected


async def _resolve_candidates(
    files: Sequence[CandidateFile],
    raw_client: RawFetcher | None,
) -> list[tuple[MergedFile, str | None, str | None]]:
    """Resuelve el codigo de cada candidato; las descargas van siempre en serie."""
    needs_fetch = any(
        file.code is None and file.locations and file.ref for file in files
    )
    if needs_fetch and raw_client is None:
        async with RawGitHubClient() as client:
            return await _resolve_candidates(files, client)

    resolved: list[tuple[MergedFile, str | None, str | None]] = []
    for file in files:
        if not file.locations:
            continue
        merged = MergedFile(file.sha, {}, file.queries, file.locations)
        if file.code is not None:
            resolved.append((merged, file.code, None))
            continue
        if not file.ref:
            resolved.append((merged, None, "the search result carries no ref to fetch"))
            continue
        assert raw_client is not None
        first = file.locations[0]
        try:
            code = await raw_client.get_file_contents(first.repo, first.path, file.ref)
        except GitHubError as error:
            resolved.append((merged, None, _github_reason(error)))
        else:
            resolved.append((merged, code, None))
    return resolved


async def _rank(
    rank: Ranker, source: str, found: list[tuple[MergedFile, Subtree]]
) -> tuple[Candidate, ...]:
    """Un coseno por subarbol. Corre en un thread para no bloquear el event loop."""
    if not found:
        return ()

    scores = await asyncio.to_thread(
        rank, textwrap.dedent(source).strip(), [subtree.code for _, subtree in found]
    )
    return tuple(
        Candidate(file, subtree, score) for (file, subtree), score in zip(found, scores)
    )


def _language_label(normalized: str) -> str:
    return "TypeScript" if normalized == "typescript" else "Python"


def ensure_supported_language(language: str) -> str:
    """Normaliza el lenguaje declarado o inferido, o falla si no es soportado."""
    normalized = language.strip().lower()
    if normalized not in SUPPORTED_LANGUAGES:
        raise SearchError(
            f"Unsupported language {language!r}: only Python ('python') and TypeScript "
            "('typescript') snippets are supported. Provide Python or TypeScript source code.",
            ERROR_UNSUPPORTED_LANGUAGE,
        )
    return normalized


def extract_seed_tags(source: str, language: str = "python") -> Tiers:
    """Saca los Seed Tags del lenguaje pedido o falla con `unsupported_language`."""
    normalized = ensure_supported_language(language)
    if looks_like_other_language(source, normalized):
        label = _language_label(normalized)
        raise SearchError(
            f"The snippet does not appear to be written in {label}. "
            "Only Python ('python') and TypeScript ('typescript') snippets are supported.",
            ERROR_UNSUPPORTED_LANGUAGE,
        )
    return extract_tags(source, normalized)


def _searchable(
    queries: list[tuple[str, SearchQuery]], *, confirmed: bool = False
) -> tuple[tuple[str, SearchQuery], ...]:
    if not queries:
        message = (
            "No confirmed tags produced a searchable query. Pass at least one "
            "non-empty tag using kinds 'syntactic', 'conceptual', 'paradigm' "
            "(or 'tiers' alone)."
            if confirmed
            else "The snippet has no distinctive terms to build a search query. "
            "Expand semantic tags from the snippet's intent and retry with "
            "'llm_tags' (kinds: 'syntactic', 'conceptual', 'paradigm'), or ask "
            "the user for a fuller Python or TypeScript function or class."
        )
        raise SearchError(message, ERROR_NOTHING_TO_SEARCH)
    return tuple(queries)


def _anchors(tiers: Tiers, extra: Sequence[str]) -> tuple[str, ...]:
    # Lo conceptual y las alternativas que ast_grep no ve entran por `extra`
    return tuple(dict.fromkeys([*tiers.apis, *tiers.structures, *extra]))


def _queries_per_kind(
    tags: Sequence[SelectedTag], kinds: Sequence[str], language: str
) -> list[tuple[str, SearchQuery]]:
    """Una query por tipo, en el orden de `kinds`. Un tipo sin nada buscable no
    arma query."""
    queries: list[tuple[str, SearchQuery]] = []
    for kind in kinds:
        query = build_query([tag.text for tag in tags if tag.kind == kind], language)
        if isinstance(query, SearchQuery):
            queries.append((kind, query))
    return queries


def _coerce_llm_tags(
    llm_tags: TagSet | Sequence[SelectedTag] | None, tiers: Tiers, language: str
) -> TagSet | None:
    if llm_tags is None or isinstance(llm_tags, TagSet):
        return llm_tags
    for tag in llm_tags:
        if tag.kind not in KINDS:
            raise SearchError(
                f"Invalid LLM tag kind {tag.kind!r} for tag {tag.text!r}: expected "
                f"one of {', '.join(KINDS)}. Retry 'llm_tags' using only "
                "'syntactic', 'conceptual', or 'paradigm'.",
                ERROR_INVALID_TAG,
            )
        cleaned = tag.text.replace('"', "").strip()
        if len(cleaned) > MAX_TAG_LENGTH:
            raise SearchError(
                f"Tag {cleaned[:30]!r}... is {len(cleaned)} characters long "
                f"(maximum is {MAX_TAG_LENGTH}). Shorten it to a single identifier "
                "or a 1-3 word phrase and retry.",
                ERROR_INVALID_TAG,
            )
    return TagSet.from_pairs(
        ((t.text, t.kind) for t in llm_tags),
        tiers=tiers,
        language=language,
    )


def _plan_from_tiers(
    tiers: Tiers,
    language: str,
    *,
    llm_tags: TagSet | None = None,
    llm_error: str | None = None,
) -> QueryPlan:
    if llm_tags is not None and llm_tags.language:
        ensure_supported_language(llm_tags.language)
    pool = select(tiers, llm_tags, language)
    selected = tuple(SelectedTag(t.text, t.kind) for t in pool if t.selected)
    queries = _searchable(_queries_per_kind(selected, TAG_KINDS, language))
    llm_anchors = [tag.text for tag in llm_tags.tags] if llm_tags else []
    return QueryPlan(
        tiers, selected, queries, _anchors(tiers, llm_anchors), pool, llm_tags, llm_error
    )


def _confirmed_plan(source: str, language: str, tags: Sequence[SelectedTag]) -> QueryPlan:
    """Una query por tipo con los tags que confirmo el usuario. Los tiers se
    recalculan: son deterministicos y no cuestan nada."""
    normalized = ensure_supported_language(language)
    selected = tuple(SelectedTag(_valid_text(tag), tag.kind) for tag in tags)
    kinds = {tag.kind for tag in tags}
    # La query de tiers reemplaza a las del LLM: juntas pasarian las tres
    # requests de code search que gasta una busqueda
    if QUERY_TIERS in kinds and len(kinds) > 1:
        raise SearchError(
            f"Cannot mix {QUERY_TIERS!r} tags with semantic kinds ({', '.join(KINDS)}) "
            "because a search runs at most three queries. Assign all tags to "
            "'syntactic', 'conceptual', or 'paradigm', or send only 'tiers' tags.",
            ERROR_INVALID_TAG,
        )
    queries = _queries_per_kind(selected, TAG_KINDS, normalized)
    tiers = extract_seed_tags(source, normalized)
    anchors = _anchors(tiers, [tag.text for tag in selected])
    return QueryPlan(tiers, selected, _searchable(queries, confirmed=True), anchors)


def _valid_text(tag: SelectedTag) -> str:
    """El texto del tag, o un 422 antes de llamar a GitHub."""
    text = tag.text.strip()
    if not text:
        raise SearchError(
            "A confirmed tag is empty or whitespace-only. Remove blank tags or "
            "replace them with a concrete identifier or domain term.",
            ERROR_INVALID_TAG,
        )
    if len(text) > MAX_TAG_LENGTH:
        raise SearchError(
            f"Tag {text[:30]!r}... is {len(text)} characters long "
            f"(maximum is {MAX_TAG_LENGTH}). Shorten it to a single identifier "
            "or a 1-3 word phrase and retry.",
            ERROR_INVALID_TAG,
        )
    if tag.kind not in TAG_KINDS:
        raise SearchError(
            f"Unknown tag kind {tag.kind!r} for tag {text!r}: expected one of "
            f"{', '.join(TAG_KINDS)}. Use 'syntactic', 'conceptual', or 'paradigm' "
            "(or 'tiers' alone for AST-only search).",
            ERROR_INVALID_TAG,
        )
    # Las comillas ya delimitan las frases de varias palabras en 'q'
    if '"' in text:
        raise SearchError(
            f"The tag {text!r} contains a double quote ('\"'), which breaks GitHub "
            "query quoting. Remove double quotes from the tag text; multi-word "
            "phrases are quoted automatically.",
            ERROR_INVALID_TAG,
        )
    return text


async def _run_queries(
    github: GitHubClient, queries: list[tuple[str, SearchQuery]]
) -> tuple[list[QueryRun], RateLimit | None]:
    """Corre las queries una por una: GitHub pide requests en serie y no
    concurrentes, para no pisar el limite secundario. Una que falla no corta
    las otras; si fallan todas, sale el error de la primera."""
    runs: list[QueryRun] = []
    errors: list[GitHubError] = []
    rate_limit: RateLimit | None = None
    for kind, query in queries:
        try:
            response = await github.search_code(q=query.q, per_page=MAX_CANDIDATE_FILES)
        except GitHubError as error:
            errors.append(error)
            runs.append(QueryRun(kind, query, error=_github_reason(error)))
            continue
        # El ultimo que respondio trae el limite mas al dia
        rate_limit = response.rate_limit or rate_limit
        runs.append(QueryRun(kind, query, body=response.body))
    if len(errors) == len(runs):
        raise errors[0]
    return runs, rate_limit


async def _llm_tags(
    llm: TagExtractor | None, source: str, language: str | None, tiers: Tiers
) -> tuple[TagSet | None, str | None]:
    # El LLM es un complemento: si no esta o falla, la corrida sigue con el grep
    if llm is None:
        return None, None
    try:
        return await llm.extract_tags(source, language=language, tiers=tiers), None
    except LlmError as error:
        return None, error.code


def _as_query_batches(hits: Any) -> list[tuple[str, Any]]:
    if hits is None:
        return []
    if isinstance(hits, Mapping):
        if (
            "items" in hits
            and isinstance(hits["items"], Sequence)
            and not isinstance(hits["items"], (str, bytes))
        ):
            return [("", hits)]
        if any(key in hits for key in ("path", "repository", "repo", "sha")):
            return [("", [hits])]
        return [(str(kind), _expand_candidates(body)) for kind, body in hits.items()]
    if isinstance(hits, Sequence) and not isinstance(hits, (str, bytes)):
        if not hits:
            return []
        if all(
            isinstance(entry, tuple) and len(entry) == 2 and isinstance(entry[0], str)
            for entry in hits
        ):
            return [(kind, _expand_candidates(body)) for kind, body in hits]
        return [("", _expand_candidates(hits))]
    return []


def _expand_candidates(body: Any) -> Any:
    if (
        isinstance(body, Sequence)
        and not isinstance(body, (str, bytes))
        and any(isinstance(item, CandidateFile) for item in body)
    ):
        expanded: list[Any] = []
        for item in body:
            if isinstance(item, CandidateFile):
                expanded.extend(
                    {
                        "sha": item.sha,
                        "repo": loc.repo,
                        "path": loc.path,
                        "html_url": loc.html_url,
                        "ref": item.ref,
                        "code": item.code,
                        "queries": item.queries,
                    }
                    for loc in item.locations
                )
            else:
                expanded.append(item)
        return expanded
    return body


async def _fetch(
    github: GitHubClient, file: MergedFile
) -> tuple[MergedFile, str | None, str | None]:
    """El archivo de un resultado, o el motivo por el que no se pudo traer.

    Nunca llega uno privado: merge_files ya los dejo afuera (#8).
    """
    if file.ref is None:
        return file, None, "the search result carries no ref to fetch"

    first = file.locations[0]
    try:
        response = await github.get_file_contents(first.repo, first.path, file.ref)
    except GitHubError as error:
        return file, None, _github_reason(error)
    return file, response.body, None


def _github_reason(error: GitHubError) -> str:
    # El motivo sale del code estable, no de la prosa de GitHub (#9)
    return f"{error.code}: {error.message}"
