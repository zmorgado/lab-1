---
name: snippet-search
description: Find functionally similar public Python or TypeScript code on GitHub via the zero-credential lab-1 MCP server (`prepare_search` and `rank_candidates`), using your own LLM and GitHub credentials.
---

# Snippet Search (`lab-1`)

Break self-referential debugging and refactoring loops by comparing a concrete Python or TypeScript **Snippet** against functionally equivalent public **Candidate Subtrees** isolated with tree-sitter and ranked by `nomic-ai/CodeRankEmbed` cosine similarity.

The `lab-1` MCP server holds **zero credentials** (no `GITHUB_TOKEN`, no `GEMINI_API_KEY`). You supply the semantic reasoning (your own LLM) and the GitHub search calls (your own `gh` CLI or GitHub MCP).

## When to Invoke

Use this skill selectively at these three high-value moments:

1. **Debugging circuit-breaker (Loop 4):** after **>= 2 failed fix attempts** or oscillating tests on the same Python or TypeScript function or class.
2. **Refactor planning (Loop 2):** before editing an **existing non-trivial Python or TypeScript function or class**.
3. **Pre-handoff hardening (Loop 5):** after tests pass on complex, reusable Python or TypeScript logic (parsers, retries, concurrency, caching, AST or data transforms) to spot edge cases missed by self-authored tests.

## When NOT to Invoke

- **Greenfield prompts** with no concrete Python or TypeScript snippet body yet (use documentation or web search instead).
- **Automatic hooks on every micro-edit** (burns GitHub's 10 req/min `search/code` quota on half-written code).
- **Trivial CRUD or app-specific glue code** where public repositories rarely offer better structural alternatives.
- **Unsupported languages** (only `python` and `typescript` are supported; JavaScript and other languages are rejected).

## 5-Step Zero-Credential Workflow

1. **Extract Seed Tags (`prepare_search`)**
   Call `prepare_search(source="<snippet>", language="python" | "typescript")`.
   You receive deterministic **Seed Tags** in `tiers` (`apis`, `structures`, `domain`), the initial **Tag Pool** (`pool`), **Query Plan** (`queries`), and AST `anchors`.
   If `tiers` has no distinctive terms, `prepare_search` returns `[nothing_to_search]`—proceed straight to step 2 with your own `llm_tags`.

2. **Expand Semantic Tags with Your Own LLM (`prepare_search`)**
   From the **Snippet** and `tiers`, propose up to **6 short tags per kind**:
   - `syntactic`: concrete identifiers, standard methods, and container types (`sorted`, `items`, `defaultdict`).
   - `conceptual`: intent and domain words programmers write in names/comments (`sort_by_value`, `ranking`, `top_k`).
   - `paradigm`: alternative idioms or libraries solving the same problem (`itemgetter`, `bisect`, `cdist`).

   Rules:
   - Keep tags short: one identifier or 1–3 words.
   - Do **not** include double quotes (`"`) or GitHub qualifiers like `language:`.
   - Drop project-internal or company-private imports; keep stdlib and well-known public packages.
   - Never invent APIs.

   Call `prepare_search(source="<snippet>", language="python" | "typescript", llm_tags=[{"tag": "...", "kind": "..."}, ...])` and keep the returned `queries` and `anchors`.

3. **Search GitHub Strictly in Series**
   GitHub's `search/code` quota is **10 requests/minute** per token. Run **one query at a time** (never in parallel), at most 3 queries per search, using your own credentials:
   - **Preferred (`gh api` — preserves `q` verbatim):**
     ```sh
     gh api -X GET search/code -f q="<q>" -f per_page=20
     ```
   - **Alternative (`gh search code`):**
     ```sh
     gh search code --limit 20 --json path,repository,sha,url -- "<terms>"
     ```
   - **Alternative (GitHub MCP):** call your client's `search_code` tool with `<q>` and collect up to 20 items per query.

   Collect responses keyed by query kind (`{"syntactic": ..., "conceptual": ..., "paradigm": ...}`). Keep private exclusion automatic—never fetch or quote private repositories.

4. **Isolate and Rank Subtrees (`rank_candidates`)**
   Call:
   ```json
   {
     "source": "<snippet>",
     "language": "python | typescript",
     "hits": {"syntactic": ..., "conceptual": ..., "paradigm": ...},
     "anchors": ["<from prepare_search>"],
     "query_text": {"syntactic": "<q>", "...": "..."},
     "max_results": 5
   }
   ```
   Leave `max_results` at `5` (default) to keep your context window compact. Missing public file contents are fetched serially from `raw.githubusercontent.com` without credentials (or you can pass inline `code` on each hit dict).

   If `results` is empty (`[]`), **read `hint` before retrying**—do not repeat the exact same query blindly.

5. **Compare and Explain with Your Own LLM**
   Compare each ranked **Candidate Subtree** against the **Snippet** directly:
   - Cite `repo/path:start_line-end_line` and score.
   - State concretely what it shares, what it handles differently or better (libraries, idioms, edge-case guards), and whether anything is worth adopting.
   - Ground every claim in the code returned; do not speculate about lines outside the excerpt.

## Local MCP Configuration

Run locally over `stdio` (default):

```json
{
  "mcpServers": {
    "snippet-search": {
      "command": "uv",
      "args": ["--directory", "/path/to/lab-1/backend", "run", "snippet-search-mcp"]
    }
  }
}
```

Or run over Streamable HTTP (serves `/mcp`, honoring `HOST` and `PORT`):

```sh
uv --directory /path/to/lab-1/backend run snippet-search-mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

Pass `--no-warmup` (or `MCP_WARMUP=0`) to skip preloading the semantic code ranker at startup. Set `EMBEDDING_MODEL` to load an alternative Hugging Face model or local directory instead of `nomic-ai/CodeRankEmbed` (optionally tune `EMBEDDING_MAX_TOKENS`, `EMBEDDING_QUERY_PREFIX`, and `EMBEDDING_TRUST_REMOTE_CODE`).
