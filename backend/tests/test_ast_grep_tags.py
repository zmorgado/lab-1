import pytest

from snippet_search.ast_grep_tags import Tiers, extract_tags, looks_like_other_language

RANK_BY_VALUE = '''
from operator import itemgetter

def rank_by_value(scores):
    """Sort the scores dictionary by value."""
    ordered = sorted(scores.items(), key=itemgetter(1), reverse=True)
    return dict(ordered)
'''


def test_candidates_are_split_by_tier_in_order_of_appearance() -> None:
    assert extract_tags(RANK_BY_VALUE) == Tiers(
        apis=("operator", "sorted", "items", "itemgetter"),
        structures=("rank_by_value",),
        domain=("sort", "scores", "dictionary"),
        # Cuales de las APIs son modulos importados: la seleccion los pone al final (#22)
        imports=("operator",),
    )


def test_ordered_puts_apis_first_then_structures_then_domain_words() -> None:
    # AC: los niveles dan el orden en que se llena la query
    assert extract_tags(RANK_BY_VALUE).ordered() == (
        "operator",
        "sorted",
        "items",
        "itemgetter",
        "rank_by_value",
        "sort",
        "scores",
        "dictionary",
    )


def test_keywords_and_generic_names_are_left_out() -> None:
    snippet = '''
class WordCounter(Base):
    def __init__(self, path):
        super().__init__()
        self.path = path

    def tally(self):
        total = 0
        while (total < len(self.path)):
            assert isinstance(self.path, str)
            print(fn(total))
            total += 1
        return (total)
'''

    # AC: ni keywords ('while', 'return'), ni builtins genericos, ni dunders,
    # ni nombres de menos de tres caracteres
    assert extract_tags(snippet).ordered() == ("WordCounter", "tally")


def test_a_lambda_counts_as_a_structure() -> None:
    snippet = '''
def sort_dictionary(d):
    return dict(sorted(d.items(), key=lambda item: item[1]))
'''

    assert extract_tags(snippet).structures == ("sort_dictionary", "lambda")


def test_a_snippet_with_nothing_distinctive_yields_no_candidates() -> None:
    assert extract_tags("x = 1\ny = x + 2\nprint(len(str(y)))\n").ordered() == ()


def test_prose_in_a_docstring_is_not_read_as_an_import() -> None:
    snippet = '''
def load_rows(path):
    """Load the rows
    from the given file."""
    return open(path).readlines()
'''

    assert extract_tags(snippet).ordered() == (
        "open",
        "readlines",
        "load_rows",
        "load",
        "rows",
    )


def test_a_soft_keyword_used_as_a_name_is_kept() -> None:
    # 'match' es keyword solo en un 'match' statement; 're.match(' es una API
    assert extract_tags("import re\nfound = re.match(pattern, line)\n").apis == ("match",)


def test_an_import_with_windows_line_endings_is_kept() -> None:
    # Un archivo con CRLF que llega por curl o 'jq -Rs' trae '\r' antes del salto
    snippet = "import numpy\r\nzeros = numpy.zeros(3)\r\n"

    assert extract_tags(snippet).apis == ("numpy", "zeros")


# --- comentarios (#35) --------------------------------------------------------
# El AST los descarta: se leen con tokenize, en los dos caminos


COMMENTED = '''
def rank(items):
    """Order by score."""
    # cosine similarity of embeddings
    return sorted(items, key=weight)
'''


def test_words_from_comments_join_the_domain_tier_after_the_docstrings() -> None:
    assert extract_tags(COMMENTED).domain == ("order", "score", "cosine", "similarity", "embeddings")


def test_a_snippet_that_does_not_parse_still_reads_its_comments() -> None:
    broken = "def rank(items):\n    # cosine similarity first\n    return sorted(items\n"

    tiers = extract_tags(broken)

    assert tiers.is_fallback
    assert tiers.domain == ("cosine", "similarity", "first")


def test_each_comment_gives_its_first_three_words_like_a_docstring() -> None:
    snippet = "def rank(items):\n    # alpha bravo charlie delta\n    return items\n"

    assert extract_tags(snippet).domain == ("alpha", "bravo", "charlie")


def test_a_hash_inside_a_string_is_not_a_comment() -> None:
    snippet = 'def rank(items):\n    label = "# cosine similarity"\n    return items\n'

    assert extract_tags(snippet).domain == ()


def test_tool_directives_are_not_prose() -> None:
    # Ni el shebang, ni la codificacion, ni lo que leen linters y type checkers.
    # De un TODO queda lo que dice, sin la marca
    snippet = (
        "#!/usr/bin/env python\n"
        "# -*- coding: utf-8 -*-\n"
        "import numpy  # noqa: F401\n"
        "value = numpy.zeros(3)  # type: ignore[attr-defined]\n"
        "# pragma: no cover\n"
        "# TODO: handle empty input\n"
    )

    assert extract_tags(snippet).domain == ("handle", "empty", "input")


@pytest.mark.parametrize(
    "snippet",
    [
        "function rank(items) {\n  return items.sort();\n}",
        "const rank = (items) => {\n  return items.slice().sort();\n};",
        "export interface RankResult {\n  score: number;\n}",
        "package main\n\nfunc main() {}",
        "pub fn solve(x: i32) -> i32 {\n    let mut y = x;\n    y\n}",
        "#include <vector>\n",
        "public class App {\n    public static void main(String[] args) {}\n}",
        "// sort items\nfoo(a, b) {",
        "def rank(items)\n  items.sort\nend",
        "SELECT id, name FROM users WHERE active = 1;",
    ],
    ids=[
        "js_function",
        "js_arrow",
        "ts_interface",
        "go",
        "rust",
        "cpp_include",
        "java",
        "c_comment",
        "ruby",
        "sql",
    ],
)
def test_looks_like_other_language_detects_non_python_syntax(snippet: str) -> None:
    assert looks_like_other_language(snippet) is True


@pytest.mark.parametrize(
    "snippet",
    [
        RANK_BY_VALUE,
        "   \n  ",
        'def split(items):\n    mid = len(items) // 2\n    return {"left": items[:mid]\n',
        'def rank(items):\n    """Call function foo(x) at https://example.com"""\n    # const x = 1; // comment\n    return sorted(items\n',
    ],
    ids=["valid_python", "blank", "broken_python_floor_div", "broken_python_with_docstring_and_comment"],
)
def test_looks_like_other_language_keeps_valid_and_broken_python(snippet: str) -> None:
    assert looks_like_other_language(snippet) is False


# --- TypeScript (#63) ---------------------------------------------------------

TS_RANK = '''
import { sortBy } from "lodash/fp";
import fs from "node:fs/promises";
import type { Item } from "@acme/core/types";
import "./local-helper";

interface ScoreEntry {
  key: string;
  score: number;
}

type ScoreMap = Record<string, number>;

enum Order {
  Asc,
  Desc,
}

/** Rank dictionary entries by numeric value. @param scores map of items */
export const rankByValue = async (scores: ScoreMap): Promise<ScoreEntry[]> => {
  // cosine similarity ranking
  const ctrl = new AbortController();
  const entries = sortBy((entry: ScoreEntry) => entry.score, []);
  console.log(entries.length, ctrl);
  return entries.filter((entry) => entry.score > 0);
};
'''


def test_typescript_candidates_split_by_tier_with_normalized_imports_and_jsdoc() -> None:
    tiers = extract_tags(TS_RANK, language="typescript")

    assert not tiers.is_fallback
    # Relative './local-helper' y 'node:fs/promises' -> 'fs' (<3 chars) quedan afuera
    assert tiers.imports == ("lodash", "@acme/core")
    assert "AbortController" in tiers.apis
    assert "sortBy" in tiers.apis
    assert "filter" in tiers.apis
    assert "console" not in tiers.apis
    assert "log" not in tiers.apis
    assert "length" not in tiers.apis
    # No se emite la palabra literal 'arrow' en structures
    assert "arrow" not in tiers.structures
    assert tiers.structures == ("ScoreEntry", "ScoreMap", "Order", "rankByValue")
    # JSDoc sin etiquetas @param ('entries' es generico en TS) + comentario //
    assert tiers.domain == ("rank", "dictionary", "cosine", "similarity", "ranking")


def test_typescript_supports_require_and_tsx_snippets() -> None:
    snippet = '''
const parser = require("fast-parser/v2");
export function TagBadge({ label }: { label: string }) {
  return <span>{parser.format(label)}</span>;
}
'''
    tiers = extract_tags(snippet, language="typescript")

    assert not tiers.is_fallback
    assert tiers.imports == ("fast-parser",)
    assert "format" in tiers.apis
    assert tiers.structures == ("TagBadge",)


def test_typescript_regex_fallback_handles_broken_snippets_and_skips_directives() -> None:
    broken = '''
// @ts-ignore
/* eslint-disable no-console */
import { debounce } from "lodash";
// debounce burst events
export const handleInput = (value: string) => {
  // TODO: throttle rapid updates
  return debounce(fetchData(value), 200
'''
    tiers = extract_tags(broken, language="typescript")

    assert tiers.is_fallback
    assert "lodash" in tiers.imports
    assert "fetchData" in tiers.apis
    assert "handleInput" in tiers.structures
    # 'debounce' ya entro por apis, asi que se excluye de domain
    assert tiers.domain == ("burst", "events", "throttle", "rapid", "updates")


@pytest.mark.parametrize(
    "snippet",
    [
        "def rank(items):\n    return sorted(items)\n",
        "from operator import itemgetter\n\ndef f(x):\n",
        "package main\n\nfunc main() {}",
        "pub fn solve(x: i32) -> i32 {\n    let mut y = x;\n    y\n}",
        "#include <vector>\n",
        "public class App {\n    public static void main(String[] args) {}\n}",
        "def rank(items)\n  items.sort\nend",
        "SELECT id, name FROM users WHERE active = 1;",
    ],
    ids=["python_def", "python_from_import", "go", "rust", "cpp", "java", "ruby", "sql"],
)
def test_looks_like_other_language_for_typescript_rejects_foreign_languages(
    snippet: str,
) -> None:
    assert looks_like_other_language(snippet, language="typescript") is True


@pytest.mark.parametrize(
    "snippet",
    [
        TS_RANK,
        "   \n  ",
        "private async fetchUser(id: string): Promise<void> {\n  const res = await fetch(id\n",
        'export const note = () => {\n  const text = "def fake(): pass";\n  return text\n',
    ],
    ids=["valid_ts", "blank", "pasted_private_method_broken", "python_inside_ts_string"],
)
def test_looks_like_other_language_for_typescript_keeps_valid_and_broken_ts(
    snippet: str,
) -> None:
    assert looks_like_other_language(snippet, language="typescript") is False
