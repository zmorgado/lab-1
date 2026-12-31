"""Servidor MCP remoto sin credenciales para `lab-1`.

Expone unicamente el motor especializado (`prepare_search` y `rank_candidates`):
extraccion/planificacion de tags con AST y ranking semantico con tree-sitter +
embeddings (`CodeRankEmbed` por defecto). No requiere `GITHUB_TOKEN` ni
`GEMINI_API_KEY`; el agente cliente expande tags con su propio LLM y busca en
GitHub con su propia credencial.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import threading
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from . import pipeline
from .config import load_settings
from .github import GitHubError
from .models import PrepareSearchRequest, PrepareSearchResponse, RankResponse, TagIn
from .pipeline import (
    MAX_EMBEDDED_SUBTREES,
    MCP_DEFAULT_MAX_RESULTS,
    Ranker,
    RawFetcher,
    SearchError,
    semantic_rank,
    warmup_ranker,
)

SERVER_INSTRUCTIONS = """\
Zero-credential functional Python and TypeScript code search engine (tree-sitter AST isolation + CodeRankEmbed semantic ranking).

When to invoke:
- Debugging circuit-breaker: after >= 2 failed fix attempts or oscillating tests on the same Python or TypeScript function or class.
- Refactor planning: before editing an existing non-trivial Python or TypeScript function or class.
- Pre-handoff hardening: reviewing complex reusable Python or TypeScript logic (parsers, retries, concurrency, caching, AST or data transforms).

When NOT to invoke:
- Greenfield prompts with no concrete Python or TypeScript snippet body yet.
- Automatic hooks on every micro-edit.
- Trivial CRUD or app-specific glue code.
- Unsupported languages (only 'python' and 'typescript' are supported; JavaScript is rejected).

Orchestration workflow:
1. Call `prepare_search(source=..., language='python' | 'typescript')` to extract deterministic Seed Tags (`tiers`).
2. Expand semantic tags (`syntactic`, `conceptual`, `paradigm`) with your own LLM and call `prepare_search(source=..., language=..., llm_tags=[...])` to build `queries` and `anchors`.
3. Run GitHub code search strictly in series (one query at a time, never in parallel) using your own `gh` CLI or GitHub MCP.
4. Call `rank_candidates(source=..., language=..., hits=..., anchors=..., query_text=..., max_results=5)` to isolate and rank public Candidate Subtrees.
5. Compare the ranked results against your Snippet using your own LLM; if `results` is empty, follow `hint` instead of retrying blindly.
"""


def _tool_error(error: SearchError | GitHubError) -> ToolError:
    """Conserva el `code` estable y el mensaje accionable para el agente cliente."""
    return ToolError(f"[{error.code}] {error.message}")


def create_mcp_server(
    *,
    warmup: bool = True,
    background_warmup: bool = False,
    warmup_fn: Callable[[], None] = warmup_ranker,
    rank: Ranker = semantic_rank,
    raw_client: RawFetcher | None = None,
) -> MCPServer:
    """Construye el servidor MCP validando configuracion sin credenciales de GitHub."""
    # Verifica el entorno sin exigir GITHUB_TOKEN/GEMINI_API_KEY ni invocar a `gh`
    load_settings(require_github_token=False)

    @asynccontextmanager
    async def lifespan(_server: MCPServer):
        if warmup:
            if background_warmup:
                # En stdio el warmup no debe bloquear el handshake initialize
                threading.Thread(
                    target=warmup_fn, name="ranker-warmup", daemon=True
                ).start()
            else:
                await asyncio.to_thread(warmup_fn)
        yield

    server = MCPServer(
        "snippet-search",
        instructions=SERVER_INSTRUCTIONS,
        lifespan=lifespan,
    )

    @server.tool(
        name="prepare_search",
        description=(
            "Extract deterministic Seed Tags from a Python or TypeScript Snippet, optionally merge "
            "semantic tags expanded by your own LLM (`llm_tags`) or validate confirmed "
            "`tags`, and return a Query Plan (`tiers`, `pool`, `queries`, `anchors`) "
            "without calling GitHub or Gemini. Call this first when triggered (debugging "
            "stuck >= 2 attempts, refactoring an existing non-trivial function/class, or "
            "hardening complex logic); skip greenfield prompts, trivial CRUD, and "
            "unsupported languages."
        ),
    )
    def prepare_search_tool(
        source: Annotated[
            str, Field(description="The Python or TypeScript Snippet (function, class, or code block)")
        ],
        language: Annotated[
            str, Field(description="Supported: 'python' or 'typescript'; case-insensitive")
        ] = "python",
        llm_tags: Annotated[
            list[TagIn] | None,
            Field(
                description=(
                    "Optional semantic tags expanded by your own LLM "
                    "(kinds: syntactic, conceptual, paradigm)"
                )
            ),
        ] = None,
        tags: Annotated[
            list[TagIn] | None,
            Field(
                description=(
                    "Optional final confirmed tags; mutually exclusive with `llm_tags`"
                )
            ),
        ] = None,
    ) -> PrepareSearchResponse:
        request = PrepareSearchRequest(
            source=source,
            language=language,
            llm_tags=llm_tags,
            tags=tags,
        )
        try:
            plan = pipeline.prepare_search(
                request.source,
                request.language,
                llm_tags=request.llm_selected_tags(),
                tags=request.confirmed_tags(),
            )
        except SearchError as error:
            raise _tool_error(error) from error
        return PrepareSearchResponse.model_validate(plan)

    @server.tool(
        name="rank_candidates",
        description=(
            "Deduplicate public GitHub search hits, exclude private repositories, fetch "
            "missing public file contents serially from raw.githubusercontent.com, isolate "
            "Python or TypeScript Candidate Subtrees with tree-sitter, and rank them with "
            "CodeRankEmbed cosine similarity. Defaults to `max_results=5` to protect your context "
            "window. When `results` is empty, read `hint` before retrying."
        ),
    )
    async def rank_candidates_tool(
        source: Annotated[
            str, Field(description="The target Python or TypeScript Snippet to compare candidates against")
        ],
        hits: Annotated[
            dict[str, Any] | list[dict[str, Any]],
            Field(
                description=(
                    "GitHub search hits from `gh api search/code`, `gh search code --json "
                    "path,repository,sha,url`, GitHub MCP, or inline `{repo, path, ref, code}` "
                    "dicts, either keyed by query kind (`{kind: hits}`) or as a flat list"
                )
            ),
        ],
        language: Annotated[
            str, Field(description="Supported: 'python' or 'typescript'; case-insensitive")
        ] = "python",
        anchors: Annotated[
            list[str] | None,
            Field(description="AST Criterion B anchors returned by `prepare_search`"),
        ] = None,
        query_text: Annotated[
            dict[str, str] | None,
            Field(description="Optional `{kind: q}` map from `prepare_search` queries"),
        ] = None,
        max_results: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_EMBEDDED_SUBTREES,
                description=(
                    f"Maximum ranked results to return (1-{MAX_EMBEDDED_SUBTREES}, default "
                    f"{MCP_DEFAULT_MAX_RESULTS} to keep agent context compact)"
                ),
            ),
        ] = MCP_DEFAULT_MAX_RESULTS,
    ) -> RankResponse:
        try:
            outcome = await pipeline.rank_candidates(
                source,
                hits,
                language=language,
                anchors=anchors or (),
                query_text=query_text or {},
                raw_client=raw_client,
                rank=rank,
                max_results=max_results,
            )
        except (SearchError, GitHubError) as error:
            raise _tool_error(error) from error
        return RankResponse.model_validate(outcome)

    return server


def main(argv: Sequence[str] | None = None) -> None:
    """Entrypoint CLI (`snippet-search-mcp`) para stdio o Streamable HTTP."""
    env_warmup = os.environ.get("MCP_WARMUP", "1").strip().lower() not in {
        "0",
        "false",
        "no",
    }
    parser = argparse.ArgumentParser(
        description="Run the zero-credential lab-1 snippet-search MCP server."
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=os.environ.get("MCP_TRANSPORT", "stdio"),
        help="MCP transport protocol (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("HOST", "127.0.0.1"),
        help="Bind host for streamable-http (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "8000")),
        help="Bind port for streamable-http (default: 8000)",
    )
    parser.add_argument(
        "--no-warmup",
        action="store_true",
        default=not env_warmup,
        help="Skip preloading the semantic code ranker during server startup",
    )
    args = parser.parse_args(argv)

    server = create_mcp_server(
        warmup=not args.no_warmup,
        background_warmup=(args.transport == "stdio"),
    )
    if args.transport == "stdio":
        server.run("stdio")
    else:
        server.run(
            "streamable-http",
            host=args.host,
            port=args.port,
            stateless_http=True,
        )


if __name__ == "__main__":
    main()
