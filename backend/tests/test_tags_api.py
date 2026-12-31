"""Tests del endpoint de tags (#7).

Gemini se mockea con respx a nivel HTTP, como GitHub en `test_app.py`: la suite
no toca la red ni gasta cuota.
"""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from snippet_search.app import create_app
from snippet_search.llm import (
    ERROR_EMPTY_SOURCE,
    ERROR_LLM_AUTH,
    ERROR_LLM_NOT_CONFIGURED,
    ERROR_LLM_QUOTA,
    ERROR_LLM_UNAVAILABLE,
)

from conftest import SETTINGS as BASE_SETTINGS
from test_llm import MODEL_TAGS, SNIPPET

SETTINGS = replace(BASE_SETTINGS, gemini_api_key="test-key")
# Con el modelo de los settings: cambiar el default no rompe los tests
GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{SETTINGS.gemini_model}:generateContent"
)


def _gemini_response() -> dict:
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(MODEL_TAGS)}]}}]}


@pytest.fixture
def client():
    with TestClient(create_app(SETTINGS)) as test_client:
        yield test_client


@respx.mock
def test_the_endpoint_returns_language_and_one_tagged_list(client: TestClient) -> None:
    respx.post(GEMINI_URL).mock(return_value=httpx.Response(200, json=_gemini_response()))

    # Sin 'language': el modelo lo infiere
    response = client.post("/api/tags", json={"source": SNIPPET})

    assert response.status_code == 200
    # El endpoint saco los tiers del snippet: por eso sabe que tags ya eran semilla
    assert response.json() == {
        "language": "Python",
        "tags": [
            {"tag": "sorted", "kind": "syntactic", "source": "seed"},
            {"tag": "items", "kind": "syntactic", "source": "seed"},
            {"tag": "sort_by_value", "kind": "conceptual", "source": "llm"},
            {"tag": "ranking", "kind": "conceptual", "source": "llm"},
            {"tag": "dictionary", "kind": "conceptual", "source": "seed"},
            {"tag": "lambda", "kind": "paradigm", "source": "seed"},
            {"tag": "itemgetter", "kind": "paradigm", "source": "llm"},
        ],
    }


@respx.mock
def test_another_declared_language_is_rejected_before_calling_the_model(
    client: TestClient,
) -> None:
    gemini = respx.post(GEMINI_URL).mock(
        return_value=httpx.Response(200, json=_gemini_response())
    )

    response = client.post("/api/tags", json={"source": SNIPPET, "language": "Go"})

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "unsupported_language"
    assert "fallback" not in body
    assert not gemini.called


@respx.mock
def test_unsupported_syntax_is_rejected_before_calling_the_model(client: TestClient) -> None:
    gemini = respx.post(GEMINI_URL).mock(
        return_value=httpx.Response(200, json=_gemini_response())
    )

    response = client.post(
        "/api/tags", json={"source": "package main\n\nfunc rank() int {\n    return 1\n}"}
    )

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "unsupported_language"
    assert "fallback" not in body
    assert not gemini.called


@respx.mock
def test_typescript_tags_are_supported_and_javascript_is_strictly_rejected(
    client: TestClient,
) -> None:
    ts_snippet = "export const rankItems = (items: number[]) => items.sort((a, b) => a - b);"
    ts_tags = {"tags": [{"tag": "sort", "kind": "syntactic"}], "language": "TypeScript"}
    gemini = respx.post(GEMINI_URL).mock(
        return_value=httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(ts_tags)}]}}]},
        )
    )

    ok_explicit = client.post("/api/tags", json={"source": ts_snippet, "language": "typescript"})
    assert ok_explicit.status_code == 200
    assert ok_explicit.json()["language"] == "TypeScript"

    ok_inferred = client.post("/api/tags", json={"source": ts_snippet})
    assert ok_inferred.status_code == 200
    assert ok_inferred.json()["language"] == "TypeScript"

    # TypeScript declarado como Python sigue rechazado antes de llamar al modelo
    calls_before = gemini.call_count
    mismatch = client.post("/api/tags", json={"source": ts_snippet, "language": "python"})
    assert mismatch.status_code == 422
    assert mismatch.json()["code"] == "unsupported_language"
    assert gemini.call_count == calls_before

    # JavaScript inferido se rechaza estrictamente aunque se haya declarado TypeScript
    js_tags = {"tags": [{"tag": "sort", "kind": "syntactic"}], "language": "JavaScript"}
    respx.post(GEMINI_URL).mock(
        return_value=httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(js_tags)}]}}]},
        )
    )
    rejected_js = client.post("/api/tags", json={"source": ts_snippet, "language": "typescript"})
    assert rejected_js.status_code == 422
    assert rejected_js.json()["code"] == "unsupported_language"


@respx.mock
def test_another_language_inferred_by_the_model_is_rejected(client: TestClient) -> None:
    java_tags = {"tags": [{"tag": "println", "kind": "syntactic"}], "language": "Java"}
    respx.post(GEMINI_URL).mock(
        return_value=httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(java_tags)}]}}]})
    )

    response = client.post("/api/tags", json={"source": 'System.out.println("hello");'})

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "unsupported_language"
    assert "fallback" not in body


def test_a_missing_source_is_a_422(client: TestClient) -> None:
    assert client.post("/api/tags", json={}).status_code == 422


def test_the_frontend_origin_may_post(client: TestClient) -> None:
    response = client.options(
        "/api/tags",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
        },
    )

    assert response.status_code == 200
    assert "POST" in response.headers["access-control-allow-methods"]


# --- errores -------------------------------------------------------------


def test_an_empty_snippet_is_rejected_without_a_fallback_hint(client: TestClient) -> None:
    response = client.post("/api/tags", json={"source": "   \n  "})

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == ERROR_EMPTY_SOURCE
    # No hay nada que extraer con ningun metodo: el grep tampoco ayuda
    assert "fallback" not in body


def test_without_a_key_the_tags_endpoint_says_llm_not_configured() -> None:
    # #1: el LLM es un complemento. Sin key el back arranca y el resto anda
    with TestClient(create_app(replace(SETTINGS, gemini_api_key=None))) as client:
        response = client.post("/api/tags", json={"source": SNIPPET})
        health = client.get("/health")

    assert response.status_code == 503
    assert response.json()["code"] == ERROR_LLM_NOT_CONFIGURED
    assert response.json()["fallback"] == "grep"
    assert health.status_code == 200


@respx.mock
@pytest.mark.parametrize(
    ("upstream_status", "expected_status", "expected_code"),
    [
        (401, 502, ERROR_LLM_AUTH),
        (429, 429, ERROR_LLM_QUOTA),
        (500, 503, ERROR_LLM_UNAVAILABLE),
    ],
)
def test_upstream_errors_map_to_http_status_with_grep_fallback(
    client: TestClient, upstream_status: int, expected_status: int, expected_code: str
) -> None:
    respx.post(GEMINI_URL).mock(
        return_value=httpx.Response(
            upstream_status, json={"error": {"message": "upstream error"}}
        )
    )

    response = client.post("/api/tags", json={"source": SNIPPET})

    assert response.status_code == expected_status
    body = response.json()
    assert body["code"] == expected_code
    assert body["fallback"] == "grep"


@respx.mock
def test_a_quota_error_forwards_retry_after(client: TestClient) -> None:
    respx.post(GEMINI_URL).mock(
        return_value=httpx.Response(
            429, json={"error": {"message": "quota exceeded"}}, headers={"Retry-After": "11"}
        )
    )

    response = client.post("/api/tags", json={"source": SNIPPET})

    assert response.status_code == 429
    assert response.json()["code"] == ERROR_LLM_QUOTA
    assert response.headers["retry-after"] == "11"
