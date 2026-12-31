"""Tests del servidor MCP sin credenciales (`mcp_server.py`)."""

from __future__ import annotations

from pathlib import Path
import threading

import httpx
import respx
from mcp import Client

from snippet_search.llm import ERROR_EMPTY_SOURCE, KIND_PARADIGM, KIND_SYNTACTIC
from snippet_search.mcp_server import create_mcp_server
from snippet_search.models import PrepareSearchResponse, RankResponse
from snippet_search.pipeline import (
    ERROR_INVALID_TAG,
    ERROR_NOTHING_TO_SEARCH,
    ERROR_UNSUPPORTED_LANGUAGE,
)

FIXTURES = Path(__file__).parent / "fixtures"
REF = "0123456789abcdef0123456789abcdef01234567"

INSERT_SORTED = """\
def insert_sorted(items, value):
    for index, current in enumerate(items):
        if value < current:
            items.insert(index, value)
            return items
    items.append(value)
    return items
"""


class StubRanker:
    """Ranker deterministico sin PyTorch: devuelve scores decrecientes."""

    def __call__(self, query: str, snippets: list[str]) -> list[float]:
        return [round(0.95 - index * 0.01, 4) for index in range(len(snippets))]


async def test_mcp_server_starts_without_credentials_and_warms_up_ranker_on_lifespan(
    monkeypatch,
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    calls = 0

    def fake_warmup() -> None:
        nonlocal calls
        calls += 1

    warm_server = create_mcp_server(warmup=True, warmup_fn=fake_warmup, rank=StubRanker())
    async with Client(warm_server) as client:
        listed = await client.list_tools()
        tools = {tool.name: tool for tool in listed.tools}

    assert calls == 1
    assert set(tools) == {"prepare_search", "rank_candidates"}
    assert tools["rank_candidates"].input_schema["properties"]["max_results"]["default"] == 5

    cold_server = create_mcp_server(warmup=False, warmup_fn=fake_warmup, rank=StubRanker())
    async with Client(cold_server) as client:
        await client.list_tools()

    assert calls == 1


async def test_mcp_server_background_warmup_runs_in_daemon_thread() -> None:
    started = threading.Event()
    release = threading.Event()

    def slow_warmup() -> None:
        started.set()
        release.wait(timeout=5)

    server = create_mcp_server(
        warmup=True,
        background_warmup=True,
        warmup_fn=slow_warmup,
        rank=StubRanker(),
    )
    async with Client(server) as client:
        listed = await client.list_tools()
        assert {tool.name for tool in listed.tools} == {"prepare_search", "rank_candidates"}
        assert started.wait(timeout=2)
    release.set()


@respx.mock
async def test_mcp_prepare_search_and_rank_candidates_end_to_end_with_gh_cli_hits() -> None:
    server = create_mcp_server(warmup=False, rank=StubRanker())

    content = (FIXTURES / "cpython_bisect.py.txt").read_bytes()
    raw_ok = respx.get(
        f"https://raw.githubusercontent.com/example-org/sorting-utils/{REF}/lib/bisect.py"
    ).mock(return_value=httpx.Response(200, content=content))
    raw_private = respx.get(
        f"https://raw.githubusercontent.com/example-org/private-only/{REF}/secret/bisect.py"
    ).mock(return_value=httpx.Response(200, content=content))

    async with Client(server) as client:
        # Paso 1: extraccion deterministica de Seed Tags
        seeds_res = await client.call_tool("prepare_search", {"source": INSERT_SORTED})
        assert not seeds_res.is_error
        seeds = PrepareSearchResponse.model_validate(seeds_res.structured_content)
        assert seeds.tiers.apis == ["insert", "append"]
        assert seeds.tiers.structures == ["insert_sorted"]

        # Paso 2: expansion con tags semanticos del agente cliente
        plan_res = await client.call_tool(
            "prepare_search",
            {
                "source": INSERT_SORTED,
                "llm_tags": [
                    {"tag": "insert", "kind": KIND_SYNTACTIC},
                    {"tag": "bisect", "kind": KIND_PARADIGM},
                ],
            },
        )
        assert not plan_res.is_error
        plan = PrepareSearchResponse.model_validate(plan_res.structured_content)
        query_text = {q.kind: q.q for q in plan.queries if q.q is not None}

        # Paso 3: ingesta de hits de gh CLI (excluye privado, descarga publico sin auth)
        gh_public = {
            "path": "lib/bisect.py",
            "sha": "sha-sorting",
            "url": f"https://github.com/example-org/sorting-utils/blob/{REF}/lib/bisect.py",
            "repository": {"nameWithOwner": "example-org/sorting-utils", "isPrivate": False},
        }
        gh_private = {
            "path": "secret/bisect.py",
            "sha": "sha-private-only",
            "url": f"https://github.com/example-org/private-only/blob/{REF}/secret/bisect.py",
            "repository": {"nameWithOwner": "example-org/private-only", "isPrivate": True},
        }
        rank_res = await client.call_tool(
            "rank_candidates",
            {
                "source": INSERT_SORTED,
                "hits": {
                    KIND_SYNTACTIC: [gh_private, gh_public],
                    KIND_PARADIGM: [gh_public],
                },
                "anchors": plan.anchors,
                "query_text": query_text,
            },
        )
        assert not rank_res.is_error
        ranked = RankResponse.model_validate(rank_res.structured_content)

    assert not raw_private.called
    assert raw_ok.called
    assert "authorization" not in raw_ok.calls.last.request.headers
    assert ranked.private_excluded == 1
    assert 0 < len(ranked.results) <= 5
    assert ranked.hint is None


async def test_mcp_rank_candidates_returns_actionable_hint_when_results_are_empty() -> None:
    server = create_mcp_server(warmup=False, rank=StubRanker())

    async with Client(server) as client:
        empty_res = await client.call_tool(
            "rank_candidates", {"source": INSERT_SORTED, "hits": []}
        )
        assert not empty_res.is_error
        empty = RankResponse.model_validate(empty_res.structured_content)
        assert empty.results == []
        assert empty.hint is not None
        assert "broaden" in empty.hint.lower()

        private_res = await client.call_tool(
            "rank_candidates",
            {
                "source": INSERT_SORTED,
                "hits": [
                    {
                        "repo": "example-org/private-only",
                        "path": "secret.py",
                        "sha": "sha-private",
                        "private": True,
                    }
                ],
            },
        )
        assert not private_res.is_error
        private_only = RankResponse.model_validate(private_res.structured_content)
        assert private_only.results == []
        assert private_only.private_excluded == 1
        assert private_only.hint is not None
        assert "private" in private_only.hint.lower()

        no_anchor_res = await client.call_tool(
            "rank_candidates",
            {
                "source": INSERT_SORTED,
                "hits": [
                    {
                        "repo": "example-org/other",
                        "path": "math_utils.py",
                        "sha": "sha-math",
                        "code": (
                            "def compute_area(width, height):\n"
                            "    total = width * height\n"
                            "    if total < 0:\n"
                            "        return 0\n"
                            "    return total\n"
                        ),
                    }
                ],
                "anchors": ["nonexistent_anchor_xyz"],
            },
        )
        assert not no_anchor_res.is_error
        no_anchor = RankResponse.model_validate(no_anchor_res.structured_content)
        assert no_anchor.results == []
        assert no_anchor.rejected["B"] > 0
        assert no_anchor.hint is not None
        assert "Criterion B" in no_anchor.hint
        assert "anchors" in no_anchor.hint


async def test_mcp_tools_return_actionable_tool_errors_with_stable_codes() -> None:
    server = create_mcp_server(warmup=False, rank=StubRanker())

    async with Client(server) as client:
        cases = [
            (
                "prepare_search",
                {"source": "x = 1\nprint(x)\n"},
                ERROR_NOTHING_TO_SEARCH,
                "llm_tags",
            ),
            (
                "prepare_search",
                {"source": INSERT_SORTED, "language": "javascript"},
                ERROR_UNSUPPORTED_LANGUAGE,
                "python",
            ),
            (
                "prepare_search",
                {"source": "function f() { return 1; }"},
                ERROR_UNSUPPORTED_LANGUAGE,
                "Python",
            ),
            (
                "prepare_search",
                {"source": INSERT_SORTED, "tags": [{"tag": 'say "hi"', "kind": "conceptual"}]},
                ERROR_INVALID_TAG,
                "double quote",
            ),
            (
                "prepare_search",
                {
                    "source": INSERT_SORTED,
                    "llm_tags": [{"tag": "insert", "kind": KIND_SYNTACTIC}],
                    "tags": [{"tag": "bisect", "kind": KIND_PARADIGM}],
                },
                ERROR_INVALID_TAG,
                "llm_tags",
            ),
            (
                "rank_candidates",
                {"source": "   \n  ", "hits": []},
                ERROR_EMPTY_SOURCE,
                "empty",
            ),
            (
                "rank_candidates",
                {"source": INSERT_SORTED, "hits": [], "language": "javascript"},
                ERROR_UNSUPPORTED_LANGUAGE,
                "python",
            ),
            (
                "rank_candidates",
                {"source": "function f() { return 1; }", "hits": []},
                ERROR_UNSUPPORTED_LANGUAGE,
                "Python",
            ),
        ]

        for tool_name, arguments, expected_code, expected_text in cases:
            res = await client.call_tool(tool_name, arguments)
            assert res.is_error is True, (tool_name, arguments, res)
            text = res.content[0].text
            assert f"[{expected_code}]" in text
            assert expected_text.lower() in text.lower()


async def test_mcp_prepare_search_and_rank_candidates_support_typescript() -> None:
    server = create_mcp_server(warmup=False, rank=StubRanker())
    ts_snippet = (
        "export function insertSorted<T>(items: T[], value: T): T[] {\n"
        "  let low = 0;\n"
        "  let high = items.length;\n"
        "  while (low < high) {\n"
        "    const mid = (low + high) >>> 1;\n"
        "    if (value < items[mid]) high = mid;\n"
        "    else low = mid + 1;\n"
        "  }\n"
        "  items.splice(low, 0, value);\n"
        "  return items;\n"
        "}\n"
    )
    ts_code = (FIXTURES / "ts_binary_search.ts.txt").read_text(encoding="utf-8")

    async with Client(server) as client:
        plan_res = await client.call_tool(
            "prepare_search",
            {"source": ts_snippet, "language": "typescript"},
        )
        assert not plan_res.is_error
        plan = PrepareSearchResponse.model_validate(plan_res.structured_content)
        assert plan.queries[0].q is not None
        assert plan.queries[0].q.endswith("language:typescript")

        rank_res = await client.call_tool(
            "rank_candidates",
            {
                "source": ts_snippet,
                "language": "typescript",
                "hits": [
                    {
                        "repo": "example-org/ts-utils",
                        "path": "src/bisect.ts",
                        "sha": "sha-ts-bisect",
                        "code": ts_code,
                    }
                ],
                "anchors": plan.anchors,
                "query_text": {q.kind: q.q for q in plan.queries if q.q is not None},
            },
        )
        assert not rank_res.is_error
        ranked = RankResponse.model_validate(rank_res.structured_content)
        # insortRight comparte el ancla 'splice' / 'insert' de prepare_search
        assert {r.name for r in ranked.results} == {"insortRight"}

        # JavaScript sigue rechazado estrictamente en MCP
        js_res = await client.call_tool(
            "prepare_search",
            {"source": ts_snippet, "language": "javascript"},
        )
        assert js_res.is_error is True
        assert f"[{ERROR_UNSUPPORTED_LANGUAGE}]" in js_res.content[0].text
