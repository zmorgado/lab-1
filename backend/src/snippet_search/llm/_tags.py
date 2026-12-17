"""Reglas puras de tags por LLM (#7, #22): prompt, schema y limpieza.

No sabe de HTTP ni de Settings: recibe el codigo ya recortado y devuelve
el prompt o el `TagSet` limpio.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final

from ..ast_grep_tags import Tiers

# El tipo decide a cual de las tres queries de #19 va el tag
KIND_SYNTACTIC: Final = "syntactic"
KIND_CONCEPTUAL: Final = "conceptual"
KIND_PARADIGM: Final = "paradigm"
KINDS: Final[tuple[str, ...]] = (KIND_SYNTACTIC, KIND_CONCEPTUAL, KIND_PARADIGM)

# De donde salio el tag. Lo decide el codigo comparando con los tiers, no el modelo
SOURCE_SEED: Final = "seed"
SOURCE_LLM: Final = "llm"

# Cada tipo llena una query de 6 tags (#19), asi que mas no sirve. El modelo a
# veces ignora el tope del prompt, por eso se aplica tambien del lado del codigo
MAX_TAGS_PER_KIND: Final = 6

SYSTEM_INSTRUCTION: Final = """\
You turn a code snippet into tags for GitHub code search, to find functional
clones of it: code that does the same thing, whether it is written the same
way or in another style or library. The search matches text, not meaning: a
tag only finds files that contain it, in code, names or comments.

You get the snippet and the seed tags a parser already pulled out of its AST,
in tiers:
- apis: imported modules and the functions and methods it calls
- structures: the names it defines (functions, classes) and constructs such
  as `lambda`
- domain: words from its docstrings and comments

Return one list of tags that covers both what the code says and what it does.
Keep the seeds that would help find code doing the same thing, drop the ones
that would not, and add what the seeds miss.

Give every tag a kind. The kind decides which search query the tag feeds:
- syntactic: the concrete identifiers, standard methods and container types a
  near-literal copy would share (`sorted`, `items`, `defaultdict`).
- conceptual: the code's goal and domain, in the words programmers write in
  names and comments. Turn the snippet's own names into intent terms and
  synonyms: `rank_dict` -> `sort_by_value`, `ranking`, `top_k`.
- paradigm: other ways to write the same thing. Alternative idioms (`lambda`
  -> `itemgetter`, a loop -> a comprehension or vectorized operations) and
  alternative libraries (`dict` -> `DataFrame`, a hand-written cosine ->
  `cdist` or `cosine_similarity`).

Also return `language`: the source language in GitHub's spelling (`Python`,
`JavaScript`, `Jupyter Notebook`, `C++`). Infer it from the code if it was not
given.

Rules:
- Prefer words that appear in real code over descriptions of it: `itemgetter`
  finds code, `higher-order function` mostly does not.
- Keep tags short: one identifier, or at most three words.
- Skip names every snippet has: `self`, `print`, `len`, `range`, `str`,
  `list`, `dict`.
- Drop imports of modules only one project would have: company-internal or
  project-local packages (`ringr_agents`, `myapp.utils`). No other repository
  contains them. Keep the standard library and well-known public packages
  (`pydantic`, `numpy`).
- When you keep a seed, copy it exactly as given.
- Never invent an API. Add only real ones: those the snippet uses or, as
  `paradigm`, those another implementation of the same thing really uses.
- At most 6 tags per kind, most relevant first: each kind feeds one query,
  and a file has to match every term in it. Fewer when the snippet is short;
  an empty kind is fine.
- Write tags, not queries: no qualifiers such as `language:`. The search
  builds the queries from the list.
- Return only the JSON object. No prose, no markdown fences.\
"""

# Schema OpenAPI que Gemini respeta al generar. Con `responseMimeType` en JSON
# la respuesta viene garantizada con esta forma, asi que no hace falta parsear
# markdown ni pedirle al modelo "devolveme JSON y nada mas"
RESPONSE_SCHEMA: Final[dict[str, Any]] = {
    "type": "OBJECT",
    "properties": {
        "tags": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "tag": {"type": "STRING"},
                    "kind": {"type": "STRING", "format": "enum", "enum": list(KINDS)},
                },
                "required": ["tag", "kind"],
                "propertyOrdering": ["tag", "kind"],
            },
        },
        "language": {"type": "STRING"},
    },
    "required": ["tags", "language"],
    "propertyOrdering": ["tags", "language"],
}


@dataclass(frozen=True)
class Tag:
    """Un tag de la lista: el texto, la query de #19 que alimenta y de donde salio."""

    text: str
    kind: str
    source: str


@dataclass(frozen=True)
class TagSet:
    """La lista de la Etapa 2, ya normalizada: la mas relevante primero."""

    tags: tuple[Tag, ...] = ()
    language: str | None = None

    def as_list(self) -> list[dict[str, str]]:
        """La forma que devuelven /api/tags y /api/search."""
        return [{"tag": t.text, "kind": t.kind, "source": t.source} for t in self.tags]

    @classmethod
    def from_pairs(
        cls,
        pairs: Iterable[tuple[str, str]],
        *,
        tiers: Tiers | None = None,
        language: str | None = None,
    ) -> "TagSet":
        """Normaliza pares `(tag, kind)` propuestos por un LLM contra los `tiers` del AST."""
        seeds = frozenset(tag.lower() for tag in tiers.ordered()) if tiers else frozenset()
        return cls(
            tags=_clean_pairs(pairs, seeds),
            language=(language.strip() or None) if isinstance(language, str) else None,
        )


def build_prompt(source: str, *, language: str | None, tiers: Tiers | None) -> str:
    """Arma el prompt de extraccion sobre el codigo ya recortado."""
    header = f"Language: {language}\n" if language else ""
    return f"{header}{_seed_lines(tiers)}Code:\n\n{source}"


def parse_tag_set(
    data: dict[str, Any], *, tiers: Tiers | None, fallback_language: str | None
) -> TagSet:
    """Normaliza la salida del modelo antes de dejarla entrar al dominio.

    El schema garantiza la forma, no el contenido: igual se filtran vacios y
    tipos desconocidos, se deduplica y se aplica el tope por tipo.
    """
    raw_tags = data.get("tags")
    pairs = (
        (tag, kind)
        for item in (raw_tags if isinstance(raw_tags, list) else ())
        if isinstance(item, dict)
        and isinstance((tag := item.get("tag")), str)
        and isinstance((kind := item.get("kind")), str)
    )
    return TagSet.from_pairs(
        pairs,
        tiers=tiers,
        language=data.get("language") or fallback_language,
    )


def _seed_lines(tiers: Tiers | None) -> str:
    """Los tiers como los lee el modelo: un renglon por tier."""
    if tiers is None:
        return ""
    # Solo los tres tiers: `imports` repite parte de `apis` e `is_fallback` es un flag (#22)
    lines = [
        f"- {name}: {', '.join(tags) or '(none)'}"
        for name, tags in (
            ("apis", tiers.apis),
            ("structures", tiers.structures),
            ("domain", tiers.domain),
        )
    ]
    return "Seed tags:\n" + "\n".join(lines) + "\n\n"


def _clean_pairs(pairs: Iterable[tuple[str, str]], seeds: frozenset[str]) -> tuple[Tag, ...]:
    """Los tags del modelo en su orden, sin vacios, repetidos ni tipos inventados."""
    kept: list[Tag] = []
    seen: set[str] = set()
    per_kind = dict.fromkeys(KINDS, 0)
    for text, kind in pairs:
        if not isinstance(text, str) or kind not in KINDS:
            continue
        # Una comilla romperia la frase en 'q', y el usuario no podria confirmar el tag (#35)
        text = text.replace('"', "").strip()
        # 'Sort' y 'sort' cuentan como el mismo tag
        key = text.lower()
        if not text or key in seen or per_kind[kind] == MAX_TAGS_PER_KIND:
            continue
        seen.add(key)
        per_kind[kind] += 1
        kept.append(Tag(text, kind, SOURCE_SEED if key in seeds else SOURCE_LLM))
    return tuple(kept)
