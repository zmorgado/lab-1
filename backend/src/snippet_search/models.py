"""Modelos de entrada y salida de la aplicacion (#4, #7, #8, #38, #43).

Reune en un solo lugar todos los esquemas Pydantic del servicio, sin importar
FastAPI, para que tanto la app HTTP como un futuro servidor MCP compartan los
mismos contratos tipados.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .llm import ExplainItem, Explanation
from .pipeline import MAX_EMBEDDED_SUBTREES, TAG_KINDS, SelectedTag
from .results import DEFAULT_MAX_RESULTS


class DomainModel(BaseModel):
    """Base para modelos que se validan directo desde dataclasses de dominio."""

    model_config = ConfigDict(from_attributes=True)


class ErrorOut(DomainModel):
    code: str = Field(description="Stable machine-readable error code")
    message: str = Field(description="Actionable explanation of what failed and how to recover")


class TiersOut(DomainModel):
    apis: list[str]
    structures: list[str]
    domain: list[str]

# --- tags (#7) ---------------------------------------------------------------


class TagsRequest(BaseModel):
    source: str = Field(description="The pasted snippet, as text")
    language: str | None = Field(
        default=None,
        description="Optional, GitHub's spelling ('Python' or 'TypeScript'). Saves the model inferring it",
    )


class TagItem(DomainModel):
    tag: str
    kind: str = Field(description="The query it feeds (#19): syntactic, conceptual or paradigm")
    source: str = Field(
        description="'seed' if it was among the AST tiers, 'llm' if the model added it"
    )


class TagsResponse(DomainModel):
    language: str | None
    tags: list[TagItem] = Field(description="Most relevant first")


# --- busqueda y preview (#4, #8, #38) ----------------------------------------


class TagIn(BaseModel):
    # El tipo no es un Literal: uno desconocido tiene que ser un 422 con el
    # code estable del pipeline, no el 422 generico de FastAPI
    tag: str
    kind: str = Field(description=f"The query it feeds: {', '.join(TAG_KINDS)}")


class PreviewRequest(BaseModel):
    source: str = Field(description="The pasted snippet, as text")
    language: str = Field(
        default="python", description="Supported: 'python' or 'typescript'; case-insensitive"
    )
    tags: list[TagIn] | None = Field(
        default=None,
        description="The tags the user selected. With them the LLM is not called again",
    )

    def selected_tags(self) -> list[SelectedTag] | None:
        if self.tags is None:
            return None
        return [SelectedTag(t.tag, t.kind) for t in self.tags]


class SearchRequest(PreviewRequest):
    # El techo es lo que llega al ranker semantico: no hay mas resultados que esos
    max_results: int = Field(
        default=DEFAULT_MAX_RESULTS,
        ge=1,
        le=MAX_EMBEDDED_SUBTREES,
        description=f"How many results to return, 1 to {MAX_EMBEDDED_SUBTREES}",
    )


class PoolTagOut(DomainModel):
    tag: str
    kind: str = Field(description="The query it feeds")
    source: str = Field(description="'seed' from the AST, 'llm' from the model")
    selected: bool = Field(
        description="Whether it goes into the queries unless the user changes it"
    )


class PreviewQueryOut(DomainModel):
    kind: str = Field(description="syntactic, conceptual, paradigm, or tiers without the LLM")
    tags: list[str] = Field(description="The selected tags that fit the query, in order")
    dropped: list[str] = Field(
        description="Selected tags left out by the 6-tag or 256-character limit"
    )
    q: str | None = Field(description="The search/code query it would send; null if none fit")


class PreviewLlmOut(DomainModel):
    error: str | None = Field(description="The LLM's error code, if it failed")


class PreviewResponse(DomainModel):
    pool: list[PoolTagOut] = Field(description="Every tag offered; empty when `tags` were sent")
    queries: list[PreviewQueryOut]
    llm: PreviewLlmOut
    is_fallback: bool = Field(
        description="The snippet didn't parse, so the regex extracted the AST tags"
    )


class PrepareSearchRequest(BaseModel):
    source: str = Field(description="The pasted Python or TypeScript snippet, as text")
    language: str = Field(
        default="python", description="Supported: 'python' or 'typescript'; case-insensitive"
    )
    llm_tags: list[TagIn] | None = Field(
        default=None,
        description="Semantic tags expanded by the client's LLM (syntactic, conceptual, paradigm)",
    )
    tags: list[TagIn] | None = Field(
        default=None,
        description="Final confirmed tags; mutually exclusive with `llm_tags`",
    )

    def llm_selected_tags(self) -> list[SelectedTag] | None:
        if self.llm_tags is None:
            return None
        return [SelectedTag(t.tag, t.kind) for t in self.llm_tags]

    def confirmed_tags(self) -> list[SelectedTag] | None:
        if self.tags is None:
            return None
        return [SelectedTag(t.tag, t.kind) for t in self.tags]


class PrepareSearchResponse(DomainModel):
    tiers: TiersOut = Field(
        description="Deterministic Seed Tags extracted from the snippet's AST or text-scan fallback"
    )
    pool: list[PoolTagOut] = Field(
        description="Weighted Tag Pool offered for selection; empty when confirmed `tags` were sent"
    )
    queries: list[PreviewQueryOut]
    anchors: list[str] = Field(
        description="AST Criterion B anchors to forward to `rank_candidates`"
    )
    is_fallback: bool = Field(
        description="The snippet didn't parse, so the regex extracted the AST tags"
    )


class QueryOut(DomainModel):
    kind: str = Field(description="syntactic, conceptual, paradigm, or tiers without the LLM")
    tags: list[str]
    q: str = Field(description="The search/code query as sent")
    error: str | None = Field(description="Why GitHub rejected it, if it did")


class LlmOut(DomainModel):
    tags: list[TagItem] | None
    error: str | None = Field(description="The LLM's error code, if it failed")


class SnippetOut(DomainModel):
    category: str
    fallback: bool
    lines: int


class LocationOut(DomainModel):
    repo: str
    path: str
    html_url: str | None


class ResultQueryOut(DomainModel):
    kind: str
    q: str


class ResultOut(DomainModel):
    rank: int
    score: float = Field(description="Semantic cosine similarity against the snippet")
    sha: str
    locations: list[LocationOut] = Field(description="Every public repo with this content")
    queries: list[ResultQueryOut] = Field(description="The queries that found its file")
    name: str
    node: str = Field(
        description=(
            "AST node type (e.g. function_definition, class_definition, "
            "function_declaration, arrow_function, method_definition, class_declaration)"
        )
    )
    parent: str | None
    start_line: int
    end_line: int
    code: str


class SkippedOut(DomainModel):
    repo: str
    path: str
    reason: str


class RankResponse(DomainModel):
    snippet: SnippetOut
    results: list[ResultOut] = Field(description="Ranked by score, at most max_results")
    rejected: dict[str, int]
    skipped: list[SkippedOut] = Field(description="Public files that could not be used")
    private_excluded: int = Field(
        description="Contents found only in private repos: counted, never named"
    )
    hint: str | None = Field(
        default=None,
        description=(
            "Actionable recovery guidance when no subtrees survived ranking; "
            "null when results are present"
        ),
    )


class SearchResponse(DomainModel):
    tiers: TiersOut
    queries: list[QueryOut]
    llm: LlmOut
    snippet: SnippetOut
    anchors: list[str]
    results: list[ResultOut] = Field(description="Ranked by score, at most max_results")
    rejected: dict[str, int]
    skipped: list[SkippedOut] = Field(description="Public files that could not be used")
    private_excluded: int = Field(
        description="Contents found only in private repos: counted, never named"
    )
    github: dict[str, Any] = Field(
        description="search/code's body per query, without private items"
    )


# --- explicaciones (#43) -----------------------------------------------------


class ExplainItemIn(BaseModel):
    rank: int = Field(description="The result's rank, as /api/search returned it")
    repo: str = Field(description="The repo the page shows it under")
    path: str
    name: str = Field(description="'Class.method' or 'function'")
    start_line: int = Field(ge=1, description="The file line where `code` starts")
    code: str


class ExplainRequest(BaseModel):
    source: str = Field(description="The pasted snippet, as text")
    results: list[ExplainItemIn] = Field(min_length=1, max_length=MAX_EMBEDDED_SUBTREES)

    def items(self) -> list[ExplainItem]:
        return [
            ExplainItem(r.rank, r.repo, r.path, r.name, r.start_line, r.code)
            for r in self.results
        ]


class HighlightOut(DomainModel):
    start: int = Field(description="First file line, inclusive")
    end: int = Field(description="Last file line, inclusive")

    @model_validator(mode="before")
    @classmethod
    def _from_tuple(cls, value: Any) -> Any:
        if isinstance(value, tuple) and len(value) == 2:
            return {"start": value[0], "end": value[1]}
        return value


class ExplanationOut(DomainModel):
    rank: int
    value: str = Field(description="What it offers next to the snippet; code names in backticks")
    suggestion: str = Field(description="What to bring into the snippet; empty if nothing")
    highlights: list[HighlightOut] = Field(
        description="The most interesting lines, at most 3 ranges"
    )


class ExplainResponse(DomainModel):
    explanations: list[ExplanationOut] = Field(
        description="In rank order. A result the model didn't explain is missing"
    )

    @classmethod
    def from_notes(cls, notes: Mapping[int, Explanation]) -> "ExplainResponse":
        return cls(
            explanations=[
                ExplanationOut(
                    rank=rank,
                    value=note.value,
                    suggestion=note.suggestion,
                    highlights=[HighlightOut.model_validate(span) for span in note.highlights],
                )
                for rank, note in sorted(notes.items())
            ]
        )
