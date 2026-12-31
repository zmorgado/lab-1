"""La corrida completa: tags, search/code, contents, AST y ranking.

GitHub y el LLM se mockean en el borde HTTP o con un stub; el ranker semantico
se reemplaza por un Ranker falso, porque lo que se prueba es el encadenado y no el
modelo (#21 AC). Los archivos que devuelve contents son los fixtures reales.
"""

import base64
from pathlib import Path

import httpx
import pytest
import respx

from snippet_search import pipeline
from snippet_search.ast_grep_tags import Tiers
from snippet_search.github import (
    ERROR_MESSAGES,
    ERROR_QUERY_INVALID,
    ERROR_UPSTREAM_UNAVAILABLE,
    GitHubClient,
    GitHubError,
)
from snippet_search.llm import (
    ERROR_EMPTY_SOURCE,
    ERROR_LLM_QUOTA,
    KIND_CONCEPTUAL,
    KIND_PARADIGM,
    KIND_SYNTACTIC,
    SOURCE_LLM,
    SOURCE_SEED,
    LlmError,
    Tag,
    TagSet,
)
from snippet_search.models import (
    ErrorOut,
    PrepareSearchRequest,
    PrepareSearchResponse,
    PreviewResponse,
    RankResponse,
    TagsResponse,
)
from snippet_search.pipeline import (
    ERROR_INVALID_TAG,
    ERROR_NOTHING_TO_SEARCH,
    ERROR_UNSUPPORTED_LANGUAGE,
    QUERY_TIERS,
    CandidateFile,
    IngestedHits,
    PlannedQuery,
    SearchError,
    SelectedTag,
    ingest_hits,
    prepare_search,
    rank_candidates,
    search,
    warmup_ranker,
)
from snippet_search.results import Result

from conftest import SETTINGS

FIXTURES = Path(__file__).resolve().parent / "fixtures"
API = "https://api.github.com"
REF = "aac85b2bc2be0db69ed886deef72c649b70260d3"

INSERT_SORTED = '''
def insert_sorted(items, value):
    """Insert value into items keeping them sorted."""
    low, high = 0, len(items)
    while low < high:
        mid = (low + high) // 2
        if value < items[mid]:
            high = mid
        else:
            low = mid + 1
    items.insert(low, value)
'''


def item(repo: str, path: str, *, private: bool = False) -> dict:
    # La forma de un item de search/code (docs/research/tests.md), con nombres inventados
    return {
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "sha": f"sha-of-{repo}-{path}",
        "url": f"{API}/repositories/1/contents/{path}?ref={REF}",
        "html_url": f"https://github.com/{repo}/blob/{REF}/{path}",
        "repository": {"full_name": repo, "private": private},
    }


SORTING = item("example-org/sorting-utils", "lib/bisect.py")
TEMPLATE = item("example-org/django-template", "users/models.py")
PRIVATE = item("example-org/private-sorting", "lib/bisect.py", private=True)
GONE = item("example-org/gone", "lib/missing.py")

# Un LLM que deja dos queries: 'insert' (sintactica) y 'value' (conceptual)
TWO_KINDS = TagSet(
    tags=(
        Tag("insert", KIND_SYNTACTIC, SOURCE_SEED),
        Tag("value", KIND_CONCEPTUAL, SOURCE_SEED),
    )
)


def mock_search(*items: dict) -> respx.Route:
    return respx.get(f"{API}/search/code").mock(
        return_value=httpx.Response(
            200, json={"total_count": len(items), "incomplete_results": False, "items": list(items)}
        )
    )


def mock_searches(by_q: dict[str, list[dict]]) -> respx.Route:
    """search/code con una respuesta por query; una que no esta vuelve vacia."""

    def respond(request: httpx.Request) -> httpx.Response:
        items = by_q.get(request.url.params["q"], [])
        return httpx.Response(
            200, json={"total_count": len(items), "incomplete_results": False, "items": items}
        )

    return respx.get(f"{API}/search/code").mock(side_effect=respond)


def mock_contents(entry: dict, fixture: str) -> respx.Route:
    content = (FIXTURES / f"{fixture}.py.txt").read_bytes()
    return respx.get(
        f"{API}/repos/{entry['repository']['full_name']}/contents/{entry['path']}"
    ).mock(
        return_value=httpx.Response(
            200,
            json={"content": base64.b64encode(content).decode(), "encoding": "base64"},
        )
    )


class StubLlm:
    def __init__(self, tags: TagSet | None = None, error: LlmError | None = None) -> None:
        self.tags = tags or TagSet()
        self.error = error
        self.tiers: Tiers | None = None

    async def extract_tags(
        self, source: str, *, language: str | None = None, tiers: Tiers | None = None
    ) -> TagSet:
        self.tiers = tiers
        if self.error is not None:
            raise self.error
        return self.tags


def kinds(result: Result) -> tuple[str, ...]:
    """Los tipos de query que encontraron el archivo de un resultado."""
    return tuple(query.kind for query in result.queries)


class StubRanker:
    """Puntua por largo del codigo: determinista y distinto para cada candidato."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []

    def __call__(self, query: str, snippets: list[str]) -> list[float]:
        self.calls.append((query, snippets))
        return [len(snippet) / 10_000 for snippet in snippets]


@pytest.fixture
async def github():
    async with GitHubClient(SETTINGS) as client:
        yield client


@respx.mock
async def test_a_full_run_ranks_the_surviving_subtrees(github: GitHubClient) -> None:
    mock_search(SORTING)
    contents = mock_contents(SORTING, "cpython_bisect")
    rank = StubRanker()

    outcome = await search(github, INSERT_SORTED, "python", llm=StubLlm(), rank=rank)

    # El archivo se pidio en el commit que dio search/code
    assert contents.calls.last.request.url.params["ref"] == REF
    assert {r.name for r in outcome.results} == {
        "bisect_left", "bisect_right", "insort_left", "insort_right",
    }
    # Ordenados por score, de mayor a menor, y numerados
    scores = [r.score for r in outcome.results]
    assert scores == sorted(scores, reverse=True)
    assert [r.rank for r in outcome.results] == [1, 2, 3, 4]
    assert outcome.results[0].locations[0].repo == "example-org/sorting-utils"
    # El ranker recibe el snippet y el codigo de cada subarbol
    query, snippets = rank.calls[0]
    assert query.startswith("def insert_sorted")
    assert all(snippet.startswith("def ") for snippet in snippets)


@respx.mock
async def test_the_user_picks_how_many_results_come_back(github: GitHubClient) -> None:
    mock_search(SORTING)
    mock_contents(SORTING, "cpython_bisect")

    outcome = await search(
        github, INSERT_SORTED, "python", llm=StubLlm(), rank=StubRanker(), max_results=2
    )

    assert [r.rank for r in outcome.results] == [1, 2]
    # Se puntuaron los cuatro: el corte es solo de lo que se muestra
    assert len(outcome.candidates) == 4


@respx.mock
async def test_files_that_cannot_be_used_are_skipped_with_a_reason(github: GitHubClient) -> None:
    mock_search(SORTING, TEMPLATE, PRIVATE, GONE)
    mock_contents(SORTING, "cpython_bisect")
    mock_contents(TEMPLATE, "cookiecutter_users_models")
    private = respx.get(f"{API}/repos/example-org/private-sorting/contents/lib/bisect.py")
    respx.get(f"{API}/repos/example-org/gone/contents/lib/missing.py").mock(
        return_value=httpx.Response(404, json={"message": "Not Found"})
    )

    outcome = await search(github, INSERT_SORTED, "python", llm=StubLlm(), rank=StubRanker())

    reasons = {skipped.repo: skipped.reason for skipped in outcome.skipped}
    assert reasons == {
        "example-org/django-template": "syntax error at line 1: not valid Python",
        "example-org/gone": f"{ERROR_UPSTREAM_UNAVAILABLE}: {ERROR_MESSAGES[ERROR_UPSTREAM_UNAVAILABLE]}",
    }
    # El privado ni se pide ni se nombra (#8): solo se cuenta
    assert not private.called
    assert outcome.private_excluded == 1
    assert {loc.repo for r in outcome.results for loc in r.locations} == {
        "example-org/sorting-utils"
    }


@respx.mock
async def test_llm_tags_join_the_anchors(github: GitHubClient) -> None:
    mock_search(SORTING)
    mock_contents(SORTING, "cpython_bisect")
    llm = StubLlm(
        TagSet(
            tags=(
                Tag("binary search", KIND_CONCEPTUAL, SOURCE_LLM),
                Tag("generator", KIND_PARADIGM, SOURCE_LLM),
            )
        )
    )

    outcome = await search(github, INSERT_SORTED, "python", llm=llm, rank=StubRanker())

    # El AST primero; despues el LLM, en el orden de su lista
    assert outcome.anchors == ("insert", "insert_sorted", "binary search", "generator")
    assert outcome.llm_error is None
    # El LLM recibio los tiers del snippet
    assert llm.tiers == outcome.tiers


@respx.mock
async def test_each_kind_of_tag_runs_its_own_query(github: GitHubClient) -> None:
    search_route = mock_search(SORTING)
    mock_contents(SORTING, "cpython_bisect")
    # Se quedo con 'insert' y 'value' y sumo 'bisect'; 'insert_sorted' e 'into' no le sirven
    llm = StubLlm(
        TagSet(
            tags=(
                Tag("insert", KIND_SYNTACTIC, SOURCE_SEED),
                Tag("value", KIND_CONCEPTUAL, SOURCE_SEED),
                Tag("bisect", KIND_PARADIGM, SOURCE_LLM),
            )
        )
    )

    outcome = await search(github, INSERT_SORTED, "python", llm=llm, rank=StubRanker())

    # Una por tipo, en serie y en el orden de los tipos
    sent = [call.request.url.params["q"] for call in search_route.calls]
    assert sent == ["insert language:python", "value language:python", "bisect language:python"]
    assert [run.kind for run in outcome.queries] == [KIND_SYNTACTIC, KIND_CONCEPTUAL, KIND_PARADIGM]
    # El seed que el LLM descarto no entra en ninguna
    assert not any("insert_sorted" in q for q in sent)


@respx.mock
async def test_files_found_by_more_queries_are_fetched_first(
    github: GitHubClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "MAX_CANDIDATE_FILES", 1)
    # TEMPLATE sale primero en la sintactica, pero SORTING lo encontraron las dos
    mock_searches(
        {"insert language:python": [TEMPLATE, SORTING], "value language:python": [SORTING]}
    )
    template = mock_contents(TEMPLATE, "cookiecutter_users_models")
    mock_contents(SORTING, "cpython_bisect")

    outcome = await search(github, INSERT_SORTED, "python", llm=StubLlm(TWO_KINDS), rank=StubRanker())

    assert not template.called
    assert {kinds(r) for r in outcome.results} == {(KIND_SYNTACTIC, KIND_CONCEPTUAL)}


@respx.mock
async def test_the_same_content_in_two_repos_is_one_file_fetched_from_the_public_one(
    github: GitHubClient,
) -> None:
    private_copy = {**PRIVATE, "sha": SORTING["sha"]}
    mock_searches(
        {"insert language:python": [private_copy], "value language:python": [SORTING]}
    )
    private = respx.get(f"{API}/repos/example-org/private-sorting/contents/lib/bisect.py")
    mock_contents(SORTING, "cpython_bisect")

    outcome = await search(github, INSERT_SORTED, "python", llm=StubLlm(TWO_KINDS), rank=StubRanker())

    # Mismo sha: un solo archivo, encontrado por las dos queries, y se baja del publico
    assert not private.called
    assert outcome.skipped == ()
    # Tiene copia publica, asi que no cuenta como privado excluido
    assert outcome.private_excluded == 0
    assert {(r.locations[0].repo, kinds(r)) for r in outcome.results} == {
        ("example-org/sorting-utils", (KIND_SYNTACTIC, KIND_CONCEPTUAL))
    }


@respx.mock
async def test_a_failing_query_does_not_sink_the_others(github: GitHubClient) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.params["q"] == "insert language:python":
            return httpx.Response(422, json={"message": "Validation Failed"})
        return httpx.Response(
            200, json={"total_count": 1, "incomplete_results": False, "items": [SORTING]}
        )

    respx.get(f"{API}/search/code").mock(side_effect=respond)
    mock_contents(SORTING, "cpython_bisect")

    outcome = await search(github, INSERT_SORTED, "python", llm=StubLlm(TWO_KINDS), rank=StubRanker())

    assert {run.kind: run.error for run in outcome.queries} == {
        KIND_SYNTACTIC: f"{ERROR_QUERY_INVALID}: {ERROR_MESSAGES[ERROR_QUERY_INVALID]}",
        KIND_CONCEPTUAL: None,
    }
    assert {kinds(r) for r in outcome.results} == {(KIND_CONCEPTUAL,)}


@respx.mock
async def test_if_every_query_fails_the_search_fails(github: GitHubClient) -> None:
    respx.get(f"{API}/search/code").mock(
        return_value=httpx.Response(403, json={"message": "API rate limit exceeded"})
    )

    with pytest.raises(GitHubError) as exc:
        await search(github, INSERT_SORTED, "python", llm=StubLlm(TWO_KINDS), rank=StubRanker())

    assert exc.value.status_code == 403
    assert exc.value.code == "rate_limited"


@respx.mock
async def test_a_failing_llm_leaves_the_run_on_grep_tags(github: GitHubClient) -> None:
    mock_search(SORTING)
    mock_contents(SORTING, "cpython_bisect")
    llm = StubLlm(error=LlmError("quota", code=ERROR_LLM_QUOTA))

    outcome = await search(github, INSERT_SORTED, "python", llm=llm, rank=StubRanker())

    assert outcome.llm_error == ERROR_LLM_QUOTA
    # Sin LLM no hay tipos: una sola query con los tiers, como antes de #19,
    # ordenada por peso (#22): el nombre propio y el dominio antes que la API
    assert [(run.kind, run.query.tags) for run in outcome.queries] == [
        (QUERY_TIERS, ("insert_sorted", "value", "into", "insert"))
    ]
    assert outcome.anchors == ("insert", "insert_sorted")
    assert len(outcome.results) == 4


@respx.mock
async def test_nothing_surviving_skips_the_model(github: GitHubClient) -> None:
    mock_search(TEMPLATE)
    mock_contents(TEMPLATE, "cookiecutter_users_models")
    rank = StubRanker()

    outcome = await search(github, INSERT_SORTED, "python", llm=StubLlm(), rank=rank)

    assert outcome.results == ()
    assert rank.calls == []


@respx.mock
async def test_the_embedding_budget_keeps_the_best_anchored(
    github: GitHubClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "MAX_EMBEDDED_SUBTREES", 1)
    mock_search(SORTING)
    mock_contents(SORTING, "cpython_bisect")
    rank = StubRanker()

    outcome = await search(github, INSERT_SORTED, "python", llm=StubLlm(), rank=rank)

    assert len(rank.calls[0][1]) == 1
    assert outcome.rejected["budget"] == 3


@respx.mock
async def test_search_runs_without_an_llm_client(github: GitHubClient) -> None:
    mock_search(SORTING)
    mock_contents(SORTING, "cpython_bisect")

    outcome = await search(github, INSERT_SORTED, "python", rank=StubRanker())

    assert outcome.llm_error is None
    assert outcome.llm_tags is None
    assert [run.kind for run in outcome.queries] == [QUERY_TIERS]
    assert len(outcome.results) == 4


async def test_rank_candidates_works_with_inline_code_and_no_github_client() -> None:
    # Camino puro para MCP: codigo inline, cero red, cero token de GitHub
    source = (FIXTURES / "cpython_bisect.py.txt").read_text(encoding="utf-8")
    candidate = CandidateFile.from_location(
        repo="example-org/sorting-utils",
        path="lib/bisect.py",
        html_url=f"https://github.com/example-org/sorting-utils/blob/{REF}/lib/bisect.py",
        ref=REF,
        code=source,
    )
    rank = StubRanker()

    outcome = await rank_candidates(INSERT_SORTED, [candidate], rank=rank)

    assert outcome.skipped == ()
    assert {r.name for r in outcome.results} == {
        "bisect_left", "bisect_right", "insort_left", "insort_right",
    }
    assert [r.rank for r in outcome.results] == [1, 2, 3, 4]
    assert len(rank.calls) == 1


@respx.mock
async def test_rank_candidates_fetches_public_files_via_raw_github_without_auth() -> None:
    content = (FIXTURES / "cpython_bisect.py.txt").read_bytes()
    raw_ok = respx.get(
        f"https://raw.githubusercontent.com/example-org/sorting-utils/{REF}/lib/bisect.py"
    ).mock(return_value=httpx.Response(200, content=content))
    respx.get(
        f"https://raw.githubusercontent.com/example-org/gone/{REF}/lib/missing.py"
    ).mock(return_value=httpx.Response(404, text="404: Not Found"))

    candidates = [
        CandidateFile.from_location(
            repo="example-org/sorting-utils",
            path="lib/bisect.py",
            html_url=f"https://github.com/example-org/sorting-utils/blob/{REF}/lib/bisect.py",
            ref=REF,
        ),
        CandidateFile.from_location(
            repo="example-org/gone",
            path="lib/missing.py",
            html_url=f"https://github.com/example-org/gone/blob/{REF}/lib/missing.py",
            ref=REF,
        ),
        CandidateFile.from_location(
            repo="example-org/no-ref",
            path="lib/unknown.py",
            html_url="https://github.com/example-org/no-ref/blob/main/lib/unknown.py",
        ),
    ]

    outcome = await rank_candidates(INSERT_SORTED, candidates, rank=StubRanker())

    assert "authorization" not in raw_ok.calls.last.request.headers
    assert {r.name for r in outcome.results} == {
        "bisect_left", "bisect_right", "insort_left", "insort_right",
    }
    skipped_by_repo = {s.repo: s.reason for s in outcome.skipped}
    assert skipped_by_repo == {
        "example-org/gone": f"{ERROR_UPSTREAM_UNAVAILABLE}: {ERROR_MESSAGES[ERROR_UPSTREAM_UNAVAILABLE]}",
        "example-org/no-ref": "the search result carries no ref to fetch",
    }


def test_warmup_ranker_loads_ranker(monkeypatch: pytest.MonkeyPatch) -> None:
    called = []
    monkeypatch.setattr(pipeline, "_ranker", lambda: called.append(True))

    warmup_ranker()

    assert called == [True]


def test_prepare_search_builds_seed_tags_pool_and_tiers_query_without_llm() -> None:
    plan = prepare_search(INSERT_SORTED)

    assert plan.llm_tags is None
    assert plan.llm_error is None
    assert plan.tiers.is_fallback is False
    assert [(t.text, t.kind, t.source, t.selected) for t in plan.pool] == [
        ("insert_sorted", QUERY_TIERS, SOURCE_SEED, True),
        ("value", QUERY_TIERS, SOURCE_SEED, True),
        ("into", QUERY_TIERS, SOURCE_SEED, True),
        ("insert", QUERY_TIERS, SOURCE_SEED, True),
    ]
    assert plan.planned_queries() == (
        PlannedQuery(
            kind=QUERY_TIERS,
            tags=("insert_sorted", "value", "into", "insert"),
            dropped=(),
            q="insert_sorted value into insert language:python",
        ),
    )
    assert plan.anchors == ("insert", "insert_sorted")

    broken = 'def rank(items):\n    """Cosine ranking."""\n    return sorted(items\n'
    broken_plan = prepare_search(broken)
    assert broken_plan.tiers.is_fallback is True
    assert broken_plan.planned_queries()[0].tags == ("rank", "cosine", "ranking", "sorted")


def test_prepare_search_merges_client_llm_tags_into_weighted_pool_and_queries() -> None:
    client_tags = [
        SelectedTag("insert", KIND_SYNTACTIC),
        SelectedTag('say "bisect"', KIND_CONCEPTUAL),
        SelectedTag("INSERT", KIND_PARADIGM),
        SelectedTag("bisect_left", KIND_PARADIGM),
    ]

    plan = prepare_search(INSERT_SORTED, llm_tags=client_tags)

    assert plan.llm_tags is not None
    assert [(t.text, t.kind, t.source) for t in plan.llm_tags.tags] == [
        ("insert", KIND_SYNTACTIC, SOURCE_SEED),
        ("say bisect", KIND_CONCEPTUAL, SOURCE_LLM),
        ("bisect_left", KIND_PARADIGM, SOURCE_LLM),
    ]
    assert [(t.text, t.kind, t.source, t.selected) for t in plan.pool] == [
        ("say bisect", KIND_CONCEPTUAL, SOURCE_LLM, True),
        ("insert_sorted", KIND_SYNTACTIC, SOURCE_SEED, False),
        ("value", KIND_CONCEPTUAL, SOURCE_SEED, False),
        ("into", KIND_CONCEPTUAL, SOURCE_SEED, False),
        ("insert", KIND_SYNTACTIC, SOURCE_SEED, True),
        ("bisect_left", KIND_PARADIGM, SOURCE_LLM, True),
    ]
    assert plan.planned_queries() == (
        PlannedQuery(kind=KIND_SYNTACTIC, tags=("insert",), dropped=(), q="insert language:python"),
        PlannedQuery(
            kind=KIND_CONCEPTUAL,
            tags=("say bisect",),
            dropped=(),
            q='"say bisect" language:python',
        ),
        PlannedQuery(
            kind=KIND_PARADIGM,
            tags=("bisect_left",),
            dropped=(),
            q="bisect_left language:python",
        ),
    )
    assert plan.anchors == ("insert", "insert_sorted", "say bisect", "bisect_left")


def test_prepare_search_with_client_llm_tags_rescues_snippet_without_ast_seeds() -> None:
    snippet = "x = 1\nprint(x)\n"

    with pytest.raises(SearchError) as exc:
        prepare_search(snippet)
    assert exc.value.code == ERROR_NOTHING_TO_SEARCH

    plan = prepare_search(snippet, llm_tags=[SelectedTag("assignment", KIND_CONCEPTUAL)])
    assert plan.planned_queries() == (
        PlannedQuery(
            kind=KIND_CONCEPTUAL,
            tags=("assignment",),
            dropped=(),
            q="assignment language:python",
        ),
    )
    assert plan.anchors == ("assignment",)


async def test_prepare_search_with_confirmed_tags_tracks_dropped_and_feeds_rank_candidates() -> None:
    confirmed = [
        *(SelectedTag(f"term{n}", KIND_SYNTACTIC) for n in range(7)),
        SelectedTag("bisect", KIND_PARADIGM),
    ]

    plan = prepare_search(INSERT_SORTED, tags=confirmed)

    assert plan.pool == ()
    assert plan.planned_queries() == (
        PlannedQuery(
            kind=KIND_SYNTACTIC,
            tags=tuple(f"term{n}" for n in range(6)),
            dropped=("term6",),
            q="term0 term1 term2 term3 term4 term5 language:python",
        ),
        PlannedQuery(kind=KIND_PARADIGM, tags=("bisect",), dropped=(), q="bisect language:python"),
    )

    source = (FIXTURES / "cpython_bisect.py.txt").read_text(encoding="utf-8")
    candidate = CandidateFile.from_location(
        repo="example-org/sorting-utils",
        path="lib/bisect.py",
        html_url=f"https://github.com/example-org/sorting-utils/blob/{REF}/lib/bisect.py",
        ref=REF,
        queries=tuple(q.kind for q in plan.queries),
        code=source,
    )

    outcome = await rank_candidates(
        INSERT_SORTED,
        [candidate],
        anchors=plan.anchors,
        query_text=plan.query_text(),
        rank=StubRanker(),
    )

    assert len(outcome.results) == 4
    assert [(q.kind, q.q) for q in outcome.results[0].queries] == [
        (KIND_SYNTACTIC, "term0 term1 term2 term3 term4 term5 language:python"),
        (KIND_PARADIGM, "bisect language:python"),
    ]


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        ({"language": "Go"}, ERROR_UNSUPPORTED_LANGUAGE),
        ({"llm_tags": [SelectedTag("sorted", QUERY_TIERS)]}, ERROR_INVALID_TAG),
        ({"llm_tags": [SelectedTag("sorted", "semantic")]}, ERROR_INVALID_TAG),
        ({"llm_tags": [SelectedTag("x" * 101, KIND_CONCEPTUAL)]}, ERROR_INVALID_TAG),
        (
            {
                "llm_tags": [SelectedTag("sorted", KIND_SYNTACTIC)],
                "tags": [SelectedTag("sorted", KIND_SYNTACTIC)],
            },
            ERROR_INVALID_TAG,
        ),
    ],
    ids=["unsupported_language", "tiers_in_llm_tags", "unknown_kind", "too_long", "both_tags_args"],
)
def test_prepare_search_rejects_invalid_inputs(kwargs: dict, expected_code: str) -> None:
    with pytest.raises(SearchError) as exc:
        prepare_search(INSERT_SORTED, **kwargs)

    assert exc.value.code == expected_code


@pytest.mark.parametrize(
    "foreign_source",
    [
        "function rank(items) {\n  return items.sort();\n}",
        "package main\n\nfunc main() {}",
        "pub fn solve(x: i32) -> i32 {\n    let mut y = x;\n    y\n}",
        "#include <vector>\n",
    ],
    ids=["js", "go", "rust", "cpp"],
)
def test_prepare_search_rejects_non_python_source_even_with_default_language(
    foreign_source: str,
) -> None:
    for kwargs in ({}, {"tags": [SelectedTag("sort", KIND_SYNTACTIC)]}):
        with pytest.raises(SearchError) as exc:
            prepare_search(foreign_source, **kwargs)
        assert exc.value.code == ERROR_UNSUPPORTED_LANGUAGE


def test_prepare_search_rejects_tag_set_with_non_python_language() -> None:
    foreign = TagSet(tags=(Tag("insert", KIND_SYNTACTIC, SOURCE_SEED),), language="JavaScript")

    with pytest.raises(SearchError) as exc:
        prepare_search(INSERT_SORTED, llm_tags=foreign)

    assert exc.value.code == ERROR_UNSUPPORTED_LANGUAGE


def test_ingest_hits_accepts_query_mapping_rest_envelope_and_flat_agent_dicts() -> None:
    gh_hit = {
        "path": "lib/bisect.py",
        "sha": "sha-shared",
        "url": f"https://github.com/example-org/gh-repo/blob/{REF}/lib/bisect.py",
        "repository": {"nameWithOwner": "example-org/gh-repo", "isPrivate": False},
    }
    gh_private = {
        "path": "secret/a.py",
        "sha": "sha-private",
        "url": f"https://github.com/example-org/secret/blob/{REF}/secret/a.py",
        "repository": {"nameWithOwner": "example-org/secret", "isPrivate": True},
    }
    rest_first = {
        "path": "other.py",
        "sha": "sha-other",
        "url": f"{API}/repositories/2/contents/other.py?ref={REF}",
        "html_url": f"https://github.com/example-org/other/blob/{REF}/other.py",
        "repository": {"full_name": "example-org/other", "private": False},
    }
    rest_shared = {
        "path": "lib/bisect.py",
        "sha": "sha-shared",
        "url": f"{API}/repositories/1/contents/lib/bisect.py?ref={REF}",
        "html_url": f"https://github.com/example-org/rest-repo/blob/{REF}/lib/bisect.py",
        "repository": {"full_name": "example-org/rest-repo", "private": False},
    }

    ingested = ingest_hits(
        {
            KIND_SYNTACTIC: [gh_private, gh_hit],
            KIND_CONCEPTUAL: {"items": [rest_first, rest_shared]},
        },
        limit=1,
    )

    assert isinstance(ingested, IngestedHits)
    assert ingested.private_excluded == 1
    assert len(ingested.files) == 1
    winner = ingested.files[0]
    assert winner.sha == "sha-shared"
    assert winner.queries == (KIND_SYNTACTIC, KIND_CONCEPTUAL)
    assert winner.ref == REF
    assert [loc.repo for loc in winner.locations] == [
        "example-org/gh-repo",
        "example-org/rest-repo",
    ]

    flat = ingest_hits(
        [
            {
                "repo": "example-org/inline",
                "path": "a.py",
                "ref": REF,
                "code": "def f():\n    return 1",
                "queries": [KIND_SYNTACTIC],
            }
        ]
    )
    assert flat.files[0].locations[0].repo == "example-org/inline"
    assert flat.files[0].ref == REF
    assert flat.files[0].code == "def f():\n    return 1"
    assert flat.files[0].queries == (KIND_SYNTACTIC,)


@respx.mock
async def test_prepare_search_and_rank_candidates_run_end_to_end_on_gh_cli_hits() -> None:
    plan = prepare_search(
        INSERT_SORTED,
        llm_tags=[SelectedTag("insert", KIND_SYNTACTIC), SelectedTag("bisect", KIND_PARADIGM)],
    )
    gh_public_sorting = {
        "path": "lib/bisect.py",
        "sha": "sha-sorting",
        "url": f"https://github.com/example-org/sorting-utils/blob/{REF}/lib/bisect.py",
        "repository": {"nameWithOwner": "example-org/sorting-utils", "isPrivate": False},
    }
    gh_private_only = {
        "path": "secret/bisect.py",
        "sha": "sha-private-only",
        "url": f"https://github.com/example-org/private-only/blob/{REF}/secret/bisect.py",
        "repository": {"nameWithOwner": "example-org/private-only", "isPrivate": True},
    }
    gh_hits = {
        KIND_SYNTACTIC: [gh_private_only, gh_public_sorting],
        KIND_PARADIGM: [gh_public_sorting],
    }

    content = (FIXTURES / "cpython_bisect.py.txt").read_bytes()
    raw_ok = respx.get(
        f"https://raw.githubusercontent.com/example-org/sorting-utils/{REF}/lib/bisect.py"
    ).mock(return_value=httpx.Response(200, content=content))
    raw_private = respx.get(
        f"https://raw.githubusercontent.com/example-org/private-only/{REF}/secret/bisect.py"
    ).mock(return_value=httpx.Response(200, content=content))

    outcome = await rank_candidates(
        INSERT_SORTED,
        gh_hits,
        anchors=plan.anchors,
        query_text=plan.query_text(),
        rank=StubRanker(),
    )

    assert not raw_private.called
    assert "authorization" not in raw_ok.calls.last.request.headers
    assert outcome.private_excluded == 1
    assert len(outcome.results) == 4
    assert kinds(outcome.results[0]) == (KIND_SYNTACTIC, KIND_PARADIGM)


async def test_domain_outcomes_validate_directly_into_pydantic_models_via_from_attributes() -> None:
    req = PrepareSearchRequest(
        source=INSERT_SORTED,
        llm_tags=[
            {"tag": "insert", "kind": KIND_SYNTACTIC},
            {"tag": "bisect", "kind": KIND_PARADIGM},
        ],
    )
    assert req.llm_selected_tags() == [
        SelectedTag("insert", KIND_SYNTACTIC),
        SelectedTag("bisect", KIND_PARADIGM),
    ]
    assert req.confirmed_tags() is None

    plan = prepare_search(INSERT_SORTED, llm_tags=req.llm_selected_tags())
    mcp_plan = PrepareSearchResponse.model_validate(plan)
    web_preview = PreviewResponse.model_validate(plan)
    tags_out = TagsResponse.model_validate(plan.llm_tags)

    assert mcp_plan.tiers.apis == ["insert"]
    assert mcp_plan.tiers.structures == ["insert_sorted"]
    assert mcp_plan.anchors == list(plan.anchors)
    assert mcp_plan.is_fallback is False
    assert [p.tag for p in mcp_plan.pool if p.selected] == ["insert", "bisect"]
    assert web_preview.pool == mcp_plan.pool
    assert web_preview.queries == mcp_plan.queries
    assert web_preview.llm.error is None
    assert [t.tag for t in tags_out.tags] == ["insert", "bisect"]

    source = (FIXTURES / "cpython_bisect.py.txt").read_text(encoding="utf-8")
    outcome = await rank_candidates(
        INSERT_SORTED,
        [
            {
                "repo": "example-org/sorting-utils",
                "path": "lib/bisect.py",
                "ref": REF,
                "sha": "sha-sorting",
                "code": source,
                "queries": [KIND_SYNTACTIC],
            },
            {
                "repo": "example-org/private-only",
                "path": "secret.py",
                "sha": "sha-private",
                "private": True,
            },
        ],
        anchors=plan.anchors,
        query_text=plan.query_text(),
        rank=StubRanker(),
    )
    rank_out = RankResponse.model_validate(outcome)

    assert rank_out.private_excluded == 1
    assert rank_out.snippet.category == "function"
    assert len(rank_out.results) == 4
    assert rank_out.results[0].queries[0].kind == KIND_SYNTACTIC


async def test_actionable_errors_give_recovery_guidance_and_validate_into_error_out() -> None:
    with pytest.raises(SearchError) as no_seeds:
        prepare_search("x = 1\nprint(x)\n")
    assert no_seeds.value.code == ERROR_NOTHING_TO_SEARCH
    assert "llm_tags" in no_seeds.value.message

    with pytest.raises(SearchError) as empty_confirmed:
        prepare_search(INSERT_SORTED, tags=[])
    assert empty_confirmed.value.code == ERROR_NOTHING_TO_SEARCH
    assert "non-empty tag" in empty_confirmed.value.message

    with pytest.raises(SearchError) as quoted_tag:
        prepare_search(INSERT_SORTED, tags=[SelectedTag('say "hi"', KIND_CONCEPTUAL)])
    assert quoted_tag.value.code == ERROR_INVALID_TAG
    assert "double quote" in quoted_tag.value.message
    assert "quoted automatically" in quoted_tag.value.message

    with pytest.raises(SearchError) as mixed_kinds:
        prepare_search(
            INSERT_SORTED,
            tags=[SelectedTag("insert", QUERY_TIERS), SelectedTag("bisect", KIND_PARADIGM)],
        )
    assert mixed_kinds.value.code == ERROR_INVALID_TAG
    for kind in (KIND_SYNTACTIC, KIND_CONCEPTUAL, KIND_PARADIGM):
        assert kind in mixed_kinds.value.message

    with pytest.raises(SearchError) as empty_rank:
        await rank_candidates("   \n  ", [], rank=StubRanker())
    assert empty_rank.value.code == ERROR_EMPTY_SOURCE
    assert "empty" in empty_rank.value.message.lower()

    with pytest.raises(SearchError) as foreign_rank:
        await rank_candidates("function f() { return 1; }", [], rank=StubRanker())
    assert foreign_rank.value.code == ERROR_UNSUPPORTED_LANGUAGE
    assert "Python" in foreign_rank.value.message

    search_err = ErrorOut.model_validate(no_seeds.value)
    llm_err = ErrorOut.model_validate(LlmError("quota hit", code=ERROR_LLM_QUOTA))
    gh_err = ErrorOut.model_validate(GitHubError(403, {"message": "rate limit"}))
    assert search_err.code == ERROR_NOTHING_TO_SEARCH
    assert llm_err.code == ERROR_LLM_QUOTA and llm_err.message == "quota hit"
    assert gh_err.code == "rate_limited" and gh_err.message == ERROR_MESSAGES["rate_limited"]


# --- TypeScript (#63) ---------------------------------------------------------

TS_INSERT_SORTED = '''
/** Insert value into sorted array keeping order. */
export function insertSorted<T>(items: T[], value: T): T[] {
  let low = 0;
  let high = items.length;
  while (low < high) {
    const mid = (low + high) >>> 1;
    if (value < items[mid]) {
      high = mid;
    } else {
      low = mid + 1;
    }
  }
  items.splice(low, 0, value);
  return items;
}
'''


def test_prepare_search_supports_typescript_and_rejects_javascript() -> None:
    plan = prepare_search(TS_INSERT_SORTED, language="typescript")

    assert plan.tiers.is_fallback is False
    assert "insertSorted" in plan.tiers.structures
    assert plan.planned_queries()[0].q is not None
    assert plan.planned_queries()[0].q.endswith("language:typescript")

    with pytest.raises(SearchError) as exc:
        prepare_search(TS_INSERT_SORTED, language="javascript")
    assert exc.value.code == ERROR_UNSUPPORTED_LANGUAGE

    # Python declarado con codigo TypeScript sigue fallando
    with pytest.raises(SearchError) as mismatch:
        prepare_search(TS_INSERT_SORTED, language="python")
    assert mismatch.value.code == ERROR_UNSUPPORTED_LANGUAGE


@respx.mock
async def test_search_and_rank_candidates_run_end_to_end_for_typescript(
    github: GitHubClient,
) -> None:
    ts_hit = item("example-org/ts-utils", "src/bisect.ts")
    tsx_hit = item("example-org/ts-utils", "src/RankList.tsx")
    mock_search(ts_hit, tsx_hit)
    respx.get(f"{API}/repos/example-org/ts-utils/contents/src/bisect.ts").mock(
        return_value=httpx.Response(
            200,
            json={
                "content": base64.b64encode(
                    (FIXTURES / "ts_binary_search.ts.txt").read_bytes()
                ).decode(),
                "encoding": "base64",
            },
        )
    )
    respx.get(f"{API}/repos/example-org/ts-utils/contents/src/RankList.tsx").mock(
        return_value=httpx.Response(
            200,
            json={
                "content": base64.b64encode(
                    (FIXTURES / "ts_component.tsx.txt").read_bytes()
                ).decode(),
                "encoding": "base64",
            },
        )
    )

    outcome = await search(github, TS_INSERT_SORTED, "typescript", llm=StubLlm(), rank=StubRanker())

    assert all(run.query.q.endswith("language:typescript") for run in outcome.queries)
    # Solo insortRight comparte el ancla 'splice' / 'insert' con TS_INSERT_SORTED
    assert {r.name for r in outcome.results} == {"insortRight"}

    # Path .tsx dispara parser TSX dentro de rank_candidates
    tsx_candidate = CandidateFile.from_location(
        repo="example-org/ts-ui",
        path="components/RankList.tsx",
        code=(FIXTURES / "ts_component.tsx.txt").read_text(encoding="utf-8"),
    )
    tsx_outcome = await rank_candidates(
        "export function Demo(items: string[]) {\n"
        "  const clean = items.filter(Boolean);\n"
        "  return (\n"
        "    <ul>\n"
        "      {clean.map((x) => <li>{x}</li>)}\n"
        "    </ul>\n"
        "  );\n"
        "}\n",
        [tsx_candidate],
        language="typescript",
        anchors=("filtered",),
        rank=StubRanker(),
    )
    assert [r.name for r in tsx_outcome.results] == ["RankList"]
