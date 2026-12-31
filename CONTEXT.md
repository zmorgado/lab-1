# Snippet Search

Domain glossary for `lab-1`: finding functionally similar public Python and TypeScript code on GitHub from a pasted snippet.

## Language

**Snippet**:
The raw source code pasted or attached by the user, preserved with its original indentation as the search target.
_Avoid_: Input string, query text

**Seed Tags**:
Deterministic search terms extracted locally from the snippet's syntax tree (or text-scan fallback) in three tiers: `apis`, `structures`, and `domain`.
_Avoid_: Grep tags, raw keywords

**Tag Set**:
The deduplicated, capped list of semantic search tags produced for a snippet, each assigned a query kind (`syntactic`, `conceptual`, `paradigm`) and origin (`seed` or `llm`).
_Avoid_: Model tags, keyword list

**Tag Pool**:
The weighted list of up to 20 candidate tags combining the Tag Set and discarded Seed Tags for user review before searching.
_Avoid_: Tag dictionary, tag cache

**Query Plan**:
The pre-search plan produced from a Snippet: its Seed Tags, optional Tag Pool, built GitHub code-search queries (with dropped tags), and AST anchors, computed before spending any GitHub budget.
_Avoid_: Search preview, draft queries

**Candidate File**:
A public GitHub source file deduplicated by content `sha`, carrying its public locations and optional commit `ref` or inline code before subtree isolation.
_Avoid_: Search item, raw hit

**Candidate Subtree**:
A complete top-level function, arrow function, method, or class isolated from a public GitHub Python or TypeScript/TSX file that matches the snippet's construct category, at least one anchor, and length bounds.
_Avoid_: Code chunk, search hit

**Result Explanation**:
A concise comparison of a ranked Candidate Subtree against the Snippet—stating its value, an optional improvement suggestion, and up to three highlighted file-line ranges.
_Avoid_: Result summary, code review
