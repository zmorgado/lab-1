import base64

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from snippet_search.app import create_app
from snippet_search.models import SearchRequest

from conftest import RATE_LIMIT_HEADERS, SEARCH_BODY, SETTINGS


def no_model(query: str, snippets: list[str]) -> list[float]:
    # Ningun test de la app llega a embeber: si pasa, que se note
    raise AssertionError("the app tests should not reach the embedding ranker")


@pytest.fixture
def client():
    with TestClient(create_app(SETTINGS, rank=no_model)) as test_client:
        yield test_client


def test_health_reports_ok(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@respx.mock
def test_the_endpoint_returns_githubs_body_unchanged(client: TestClient) -> None:
    respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(200, json=SEARCH_BODY, headers=RATE_LIMIT_HEADERS)
    )

    response = client.get("/api/search/code", params={"q": '"foo" language:python'})

    assert response.status_code == 200
    # AC: la respuesta de GitHub vuelve sin tocar
    assert response.json() == SEARCH_BODY


@respx.mock
def test_search_code_forwards_the_rate_limit_headers(client: TestClient) -> None:
    respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(200, json=SEARCH_BODY, headers=RATE_LIMIT_HEADERS)
    )

    response = client.get("/api/search/code", params={"q": '"foo"'})

    # AC: el rate limit de arriba se expone, no se traga
    assert response.headers["x-ratelimit-limit"] == "10"
    assert response.headers["x-ratelimit-remaining"] == "9"
    assert response.headers["x-ratelimit-reset"] == "1790074284"
    assert response.headers["x-ratelimit-resource"] == "code_search"


@respx.mock
def test_search_code_passes_the_query_through(client: TestClient) -> None:
    route = respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(200, json=SEARCH_BODY)
    )

    client.get(
        "/api/search/code", params={"q": '"foo" language:python', "per_page": 5, "page": 2}
    )

    params = route.calls.last.request.url.params
    assert params["q"] == '"foo" language:python'
    assert params["per_page"] == "5"
    assert params["page"] == "2"


def test_search_code_requires_a_query(client: TestClient) -> None:
    response = client.get("/api/search/code")

    assert response.status_code == 422


def test_search_code_rejects_a_blank_query(client: TestClient) -> None:
    response = client.get("/api/search/code", params={"q": "   "})

    assert response.status_code == 422


@respx.mock
def test_search_code_classifies_a_rejected_query(client: TestClient) -> None:
    respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(
            422,
            json={"message": "Validation Failed", "errors": [{"message": "Only 256 chars"}]},
            headers=RATE_LIMIT_HEADERS,
        )
    )

    response = client.get("/api/search/code", params={"q": '"foo"'})

    assert response.status_code == 422
    # El status se conserva, pero el cliente recibe el code estable, no el body
    # de GitHub: la prosa de arriba puede cambiar sin aviso (#9)
    assert response.json() == {
        "code": "query_invalid",
        "message": "GitHub rejected the search query. Change the tags or the snippet and try again.",
    }
    assert "Validation Failed" not in response.text


@respx.mock
def test_rate_limit_headers_survive_an_error(client: TestClient) -> None:
    respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(
            403,
            json={"message": "API rate limit exceeded"},
            headers=RATE_LIMIT_HEADERS | {"X-RateLimit-Remaining": "0"},
        )
    )

    response = client.get("/api/search/code", params={"q": '"foo"'})

    assert response.status_code == 403
    assert response.json()["code"] == "rate_limited"
    # Justo cuando mas importa saber cuanto queda
    assert response.headers["x-ratelimit-remaining"] == "0"
    assert response.headers["x-ratelimit-reset"] == "1790074284"


@respx.mock
def test_get_file_contents_returns_plain_source(client: TestClient) -> None:
    encoded = base64.b64encode(b"import os\n\ndef foo():\n    pass\n").decode()
    respx.get(
        "https://api.github.com/repos/octocat/Hello-World/contents/app/main.py"
    ).mock(
        return_value=httpx.Response(
            200,
            json={"content": f"{encoded}\n", "encoding": "base64", "type": "file"},
            headers=RATE_LIMIT_HEADERS,
        )
    )

    response = client.get(
        "/api/contents",
        params={"repo": "octocat/Hello-World", "path": "app/main.py", "ref": "master"},
    )

    assert response.status_code == 200
    assert response.text == "import os\n\ndef foo():\n    pass\n"
    assert response.headers["content-type"].startswith("text/plain")


@respx.mock
def test_get_file_contents_handles_a_nested_path(client: TestClient) -> None:
    # El path llega como query param, asi que las barras no rompen el ruteo
    route = respx.get(
        "https://api.github.com/repos/octocat/Hello-World/contents/a/b/c/deep.py"
    ).mock(
        return_value=httpx.Response(
            200,
            json={"content": base64.b64encode(b"x = 1\n").decode(), "encoding": "base64"},
        )
    )

    response = client.get(
        "/api/contents",
        params={"repo": "octocat/Hello-World", "path": "a/b/c/deep.py", "ref": "main"},
    )

    assert response.status_code == 200
    assert route.called


@respx.mock
def test_get_file_contents_forwards_the_rate_limit(client: TestClient) -> None:
    respx.get("https://api.github.com/repos/octocat/Hello-World/contents/README").mock(
        return_value=httpx.Response(
            200,
            json={"content": base64.b64encode(b"hi").decode(), "encoding": "base64"},
            headers=RATE_LIMIT_HEADERS | {"X-RateLimit-Resource": "core"},
        )
    )

    response = client.get(
        "/api/contents",
        params={"repo": "octocat/Hello-World", "path": "README", "ref": "master"},
    )

    # contents gasta del presupuesto 'core', no del de code_search
    assert response.headers["x-ratelimit-resource"] == "core"


def test_get_file_contents_rejects_a_malformed_repo(client: TestClient) -> None:
    # Sin 'owner/name' el path de GitHub sale mal armado
    response = client.get(
        "/api/contents", params={"repo": "not-a-full-name", "path": "a.py", "ref": "main"}
    )

    assert response.status_code == 422


def test_get_file_contents_rejects_a_path_escaping_the_repo(client: TestClient) -> None:
    response = client.get(
        "/api/contents",
        params={"repo": "octocat/Hello-World", "path": "../../etc/passwd", "ref": "main"},
    )

    assert response.status_code == 422


@respx.mock
def test_get_file_contents_relays_a_missing_file(client: TestClient) -> None:
    respx.get("https://api.github.com/repos/octocat/Hello-World/contents/nope.py").mock(
        return_value=httpx.Response(404, json={"message": "Not Found"})
    )

    response = client.get(
        "/api/contents",
        params={"repo": "octocat/Hello-World", "path": "nope.py", "ref": "main"},
    )

    assert response.status_code == 404


@respx.mock
def test_an_unreachable_github_becomes_a_502(client: TestClient) -> None:
    respx.get("https://api.github.com/search/code").mock(
        side_effect=httpx.ConnectError("connection refused")
    )

    response = client.get("/api/search/code", params={"q": '"foo"'})

    assert response.status_code == 502
    # Una falla de red es un code propio, nunca un resultado vacio (#9)
    assert response.json()["code"] == "upstream_unavailable"


@respx.mock
def test_a_rejected_credential_is_reported_as_a_configuration_problem(
    client: TestClient,
) -> None:
    respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(401, json={"message": "Bad credentials"})
    )

    response = client.get("/api/search/code", params={"q": '"foo"'})

    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"
    # La copy habla de configuracion, no de la query del usuario
    assert "credential" in response.json()["message"].lower()
    assert "Bad credentials" not in response.text


@respx.mock
def test_a_malformed_query_gets_the_query_invalid_code(client: TestClient) -> None:
    response = client.get("/api/search/code", params={"q": "   "})

    assert response.status_code == 422
    assert response.json()["code"] == "query_invalid"


@respx.mock
def test_the_token_never_reaches_the_client(client: TestClient) -> None:
    respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(200, json=SEARCH_BODY, headers=RATE_LIMIT_HEADERS)
    )

    response = client.get("/api/search/code", params={"q": '"foo"'})

    # AC: la credencial vive solo del lado del servidor
    assert "ghp_fake" not in response.text
    assert "ghp_fake" not in str(response.headers)


def test_using_the_app_without_its_lifespan_says_so() -> None:
    # Sin el 'with', el lifespan no corre y no hay cliente: el error tiene que
    # explicar por que, no ser un AttributeError pelado de Starlette
    bare = TestClient(create_app(SETTINGS))

    with pytest.raises(RuntimeError, match="lifespan"):
        bare.get("/api/search/code", params={"q": '"foo"'})


@respx.mock
def test_retry_after_is_forwarded_on_a_secondary_rate_limit(client: TestClient) -> None:
    # GitHub manda Retry-After cuando frena por abuso/limite secundario: es la
    # unica pista de cuanto esperar, y el presupuesto de code_search es de 10/min
    respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(
            403,
            json={"message": "You have exceeded a secondary rate limit"},
            headers=RATE_LIMIT_HEADERS | {"Retry-After": "60"},
        )
    )

    response = client.get("/api/search/code", params={"q": '"foo"'})

    assert response.status_code == 403
    assert response.headers["retry-after"] == "60"


SORT_DICTIONARY = (
    "def sort_dictionary(d):\n"
    "    return dict(sorted(d.items(), key=lambda item: item[1]))\n"
)


@respx.mock
def test_search_sends_the_reduced_query_to_search_code(client: TestClient) -> None:
    route = respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(200, json=SEARCH_BODY)
    )

    client.post("/api/search", json={"source": SORT_DICTIONARY})

    assert (
        route.calls.last.request.url.params["q"]
        == "sort_dictionary sorted items lambda language:python"
    )


@respx.mock
def test_search_returns_the_tags_alongside_githubs_results(client: TestClient) -> None:
    respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(200, json=SEARCH_BODY)
    )

    response = client.post("/api/search", json={"source": SORT_DICTIONARY})

    # AC de #4: los tags que se mandaron viajan con los resultados. Los dos items
    # son el mismo contenido (mismo sha): queda el publico, que no trae 'url' con
    # ref, asi que ninguno llega al AST
    assert response.json() == {
        "tiers": {
            "apis": ["sorted", "items"],
            "structures": ["sort_dictionary", "lambda"],
            "domain": [],
        },
        # SETTINGS no tiene key de Gemini: una sola query, con los tiers por peso (#22)
        "queries": [
            {
                "kind": "tiers",
                "tags": ["sort_dictionary", "sorted", "items", "lambda"],
                "q": "sort_dictionary sorted items lambda language:python",
                "error": None,
            }
        ],
        "llm": {"tags": None, "error": "llm_not_configured"},
        "snippet": {"category": "function", "fallback": False, "lines": 2},
        "anchors": ["sorted", "items", "sort_dictionary", "lambda"],
        # Ninguno llego al AST: resultado vacio explicito (#8)
        "results": [],
        "rejected": {"A": 0, "C": 0, "B": 0, "length": 0, "budget": 0},
        "skipped": [
            {
                "repo": "example-org/public-sample",
                "path": "app/services/document_ai.py",
                "reason": "the search result carries no ref to fetch",
            },
        ],
        # El contenido tiene copia publica: no cuenta como privado excluido
        "private_excluded": 0,
        # Las crudas, sin el item privado (#8)
        "github": {"tiers": {**SEARCH_BODY, "items": [SEARCH_BODY["items"][0]]}},
    }


@respx.mock
def test_search_forwards_the_code_search_rate_limit(client: TestClient) -> None:
    respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(200, json=SEARCH_BODY, headers=RATE_LIMIT_HEADERS)
    )

    response = client.post("/api/search", json={"source": SORT_DICTIONARY})

    # Con varias queries por busqueda, el cliente tiene que ver cuanto le queda
    assert response.headers["x-ratelimit-remaining"] == "9"
    assert response.headers["x-ratelimit-resource"] == "code_search"


def test_the_search_response_is_typed_in_openapi(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()

    ok = schema["paths"]["/api/search"]["post"]["responses"]["200"]
    assert ok["content"]["application/json"]["schema"]["$ref"].endswith("/SearchResponse")
    # #8 y #19 programan contra esto: los resultados con su rank y donde estan
    response = schema["components"]["schemas"]["SearchResponse"]["properties"]
    assert {"results", "github", "private_excluded"} <= response.keys()
    result = schema["components"]["schemas"]["ResultOut"]["properties"]
    assert {"rank", "score", "locations", "queries", "code"} <= result.keys()


def test_max_results_defaults_to_ten_and_accepts_the_limits() -> None:
    assert SearchRequest(source="x").max_results == 10
    assert [SearchRequest(source="x", max_results=n).max_results for n in (1, 50)] == [1, 50]


@respx.mock
@pytest.mark.parametrize("max_results", [0, 51])
def test_max_results_outside_one_to_fifty_is_a_422(client: TestClient, max_results: int) -> None:
    route = respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(200, json=SEARCH_BODY)
    )

    response = client.post(
        "/api/search", json={"source": SORT_DICTIONARY, "max_results": max_results}
    )

    # Mas de 50 no se puede mostrar: es lo que llega al ranker semantico
    assert response.status_code == 422
    assert not route.called


@respx.mock
def test_a_snippet_with_nothing_distinctive_is_reported_not_searched(
    client: TestClient,
) -> None:
    route = respx.get("https://api.github.com/search/code").mock(
        return_value=httpx.Response(200, json=SEARCH_BODY)
    )

    response = client.post("/api/search", json={"source": "x = 1\nprint(x)\n"})

    assert response.status_code == 422
    assert response.json()["code"] == "nothing_to_search"
    # AC de #4: se informa, no se busca
    assert not route.called


@respx.mock
def test_a_language_other_than_python_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/api/search", json={"source": SORT_DICTIONARY, "language": "Go"}
    )

    assert response.status_code == 422
    assert response.json()["code"] == "unsupported_language"
