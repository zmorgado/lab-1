from pathlib import Path

import pytest

from snippet_search.ast_subtrees import (
    CATEGORY_CLASS,
    CATEGORY_FUNCTION,
    MAX_SUBTREE_LINES,
    Isolation,
    UnparseableSource,
    analyze_snippet,
    isolate,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"

# Una busqueda binaria de 10 lineas: del largo de las funciones de bisect.py
BINARY_SEARCH = '''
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


def fixture(name: str) -> str:
    return (FIXTURES / f"{name}.py.txt").read_text(encoding="utf-8")


def names(isolation: Isolation) -> list[str]:
    return [subtree.name for subtree in isolation.subtrees]


# --- el snippet --------------------------------------------------------------


def test_a_pasted_function_is_a_function() -> None:
    shape = analyze_snippet(BINARY_SEARCH)

    assert shape.category == CATEGORY_FUNCTION
    assert not shape.fallback
    assert shape.lines == 10


def test_a_pasted_class_is_a_class() -> None:
    shape = analyze_snippet("class Stack:\n    def push(self, x):\n        self.items.append(x)\n")

    assert shape.category == CATEGORY_CLASS


def test_a_method_pasted_with_its_indentation_is_a_function() -> None:
    shape = analyze_snippet("    def area(self):\n        return self.width * self.height\n")

    assert shape.category == CATEGORY_FUNCTION
    assert not shape.fallback


def test_a_decorated_function_is_a_function() -> None:
    shape = analyze_snippet("@cache\ndef fib(n):\n    return n if n < 2 else fib(n - 1) + fib(n - 2)\n")

    assert shape.category == CATEGORY_FUNCTION
    assert not shape.fallback


def test_loose_statements_fall_back_to_function() -> None:
    shape = analyze_snippet("import heapq\nheap = []\nheapq.heappush(heap, 3)\n")

    # Sin def ni class se compara contra funciones, y queda dicho
    assert shape.category == CATEGORY_FUNCTION
    assert shape.fallback


# --- criterios sobre archivos reales -----------------------------------------


def test_a_keeps_top_level_functions_and_methods_but_drops_nested_ones() -> None:
    isolation = isolate(fixture("cpython_textwrap"), analyze_snippet(BINARY_SEARCH), ["text"])

    # textwrap.indent define 'predicate' y 'prefixed_lines' adentro
    assert "indent" in names(isolation)
    assert "predicate" not in names(isolation)
    assert "prefixed_lines" not in names(isolation)
    assert isolation.rejected["A"] == 2


def test_a_with_a_class_snippet_keeps_classes_only() -> None:
    snippet = analyze_snippet(
        "class Counter:\n"
        "    def __init__(self):\n"
        "        self.count = 0\n"
        "    def increment(self):\n"
        "        self.count += 1\n"
        "        return self.count\n"
    )

    isolation = isolate(fixture("cpython_numbers"), snippet, ["number"])

    assert {subtree.kind for subtree in isolation.subtrees} == {"class_definition"}
    assert "Number" in names(isolation)
    assert isolation.rejected["A"] > 0


def test_c_drops_abstract_stubs_and_keeps_concrete_methods() -> None:
    isolation = isolate(fixture("cpython_numbers"), analyze_snippet(BINARY_SEARCH), ["complex"])

    # Complex.__complex__ es abstracto (solo docstring); Real.__complex__ hace algo
    survivors = [(subtree.parent, subtree.name) for subtree in isolation.subtrees]
    assert ("Real", "__complex__") in survivors
    assert ("Complex", "__complex__") not in survivors
    assert isolation.rejected["C"] > 0


def test_b_drops_subtrees_without_any_anchor() -> None:
    isolation = isolate(fixture("cpython_bisect"), analyze_snippet(BINARY_SEARCH), ["insort"])

    assert names(isolation) == ["insort_right", "insort_left"]
    assert isolation.rejected["B"] == 2


def test_b_matches_a_multi_word_tag_against_the_docstring() -> None:
    # Un tag conceptual del LLM: 'keep' y 'sorted' estan en el docstring de insort_*
    isolation = isolate(
        fixture("cpython_bisect"), analyze_snippet(BINARY_SEARCH), ["keep sorted"]
    )

    assert names(isolation) == ["insort_right", "insort_left"]


def test_b_matches_a_construct_the_code_never_names() -> None:
    # 'generator' no aparece escrito: lo ponen el 'yield' de indent y el
    # 'any(c != '-' for c in ...)' de _handle_long_word
    isolation = isolate(fixture("cpython_textwrap"), analyze_snippet(BINARY_SEARCH), ["generator"])

    assert names(isolation) == ["_handle_long_word", "indent"]
    assert all(subtree.anchors == ("generator",) for subtree in isolation.subtrees)


def test_length_drops_subtrees_far_longer_than_the_snippet() -> None:
    isolation = isolate(fixture("cpython_textwrap"), analyze_snippet(BINARY_SEARCH), ["chunks"])

    # _wrap_chunks tiene unas 70 lineas contra las 10 del snippet
    assert "_wrap_chunks" not in names(isolation)
    assert isolation.rejected["length"] > 0


def test_a_file_where_nothing_survives_is_an_empty_set() -> None:
    isolation = isolate(fixture("cpython_numbers"), analyze_snippet(BINARY_SEARCH), ["insort"])

    assert isolation.subtrees == ()


def test_a_file_that_does_not_parse_is_reported_with_its_line() -> None:
    # Un template de Jinja: GitHub lo indexa como Python, pero no lo es
    with pytest.raises(UnparseableSource, match="line 1"):
        isolate(fixture("cookiecutter_users_models"), analyze_snippet(BINARY_SEARCH), ["user"])


# --- la forma de salida ------------------------------------------------------


def test_a_subtree_carries_its_code_range_and_parent() -> None:
    isolation = isolate(fixture("cpython_textwrap"), analyze_snippet(BINARY_SEARCH), ["text"])
    method = next(s for s in isolation.subtrees if s.name == "_munge_whitespace")
    lines = fixture("cpython_textwrap").split("\n")

    assert method.parent == "TextWrapper"
    assert method.kind == "function_definition"
    assert lines[method.start_line - 1].strip().startswith("def _munge_whitespace")
    # El codigo se dedenta: el metodo arranca en la columna 0, como un snippet pegado
    assert method.code.startswith("def _munge_whitespace(self, text):")
    assert method.code.count("\n") == method.end_line - method.start_line


# --- TypeScript / TSX (#63) ---------------------------------------------------

TS_BINARY_SEARCH_SNIPPET = '''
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


def ts_fixture(name: str, ext: str = "ts") -> str:
    return (FIXTURES / f"{name}.{ext}.txt").read_text(encoding="utf-8")


def test_ts_analyze_snippet_handles_functions_arrows_classes_methods_and_loose_code() -> None:
    assert analyze_snippet(TS_BINARY_SEARCH_SNIPPET, "typescript").category == CATEGORY_FUNCTION
    assert not analyze_snippet(TS_BINARY_SEARCH_SNIPPET, "typescript").fallback

    arrow = analyze_snippet("export const double = (x: number) => x * 2;\n", "typescript")
    assert arrow.category == CATEGORY_FUNCTION
    assert not arrow.fallback

    cls = analyze_snippet("export class Cache {\n  get(k: string) { return k; }\n}\n", "typescript")
    assert cls.category == CATEGORY_CLASS
    assert not cls.fallback

    pasted_method = analyze_snippet(
        "async fetchItem(id: string): Promise<string> {\n  return id;\n}\n", "typescript"
    )
    assert pasted_method.category == CATEGORY_FUNCTION
    assert not pasted_method.fallback

    loose = analyze_snippet("const x = [1, 2, 3];\nx.sort();\n", "typescript")
    assert loose.category == CATEGORY_FUNCTION
    assert loose.fallback


def test_ts_isolate_criteria_a_c_b_and_length_on_classes_fixture() -> None:
    shape = analyze_snippet(TS_BINARY_SEARCH_SNIPPET, "typescript")
    source = ts_fixture("ts_classes")
    isolation = isolate(source, shape, ["keyFn", "items", "sort"], language="typescript")

    survivors = {(s.parent, s.name) for s in isolation.subtrees}
    assert ("PrioritySorter", "sortItems") in survivors
    assert ("PrioritySorter", "scoreArrow") in survivors
    # Anidada descartada por Criterio A
    assert not any(s.name == "helperCompare" for s in isolation.subtrees)
    assert isolation.rejected["A"] >= 1
    # Stubs {}, comentario solo, throw new Error y abstract descartados por Criterio C
    for stub in ("emptyStub", "commentOnlyStub", "notImplementedStub", "compare"):
        assert ("BaseSorter", stub) not in survivors
    assert isolation.rejected["C"] >= 3
    # Metodo largo descartado por length pruning
    assert ("PrioritySorter", "longReport") not in survivors
    assert isolation.rejected["length"] >= 1


def test_ts_isolate_class_category_drops_abstract_only_classes_and_matches_decorator() -> None:
    class_shape = analyze_snippet(
        "export class Sorter {\n"
        + "".join(f"  step{i}(x: number) {{ return x + {i}; }}\n" for i in range(25))
        + "}\n",
        "typescript",
    )
    isolation = isolate(ts_fixture("ts_classes"), class_shape, ["decorator"], language="typescript")

    assert names(isolation) == ["PrioritySorter"]
    assert isolation.subtrees[0].kind == "class_declaration"
    assert "decorator" in isolation.subtrees[0].anchors


def test_ts_isolate_matches_jsdoc_camel_case_and_construct_anchors() -> None:
    shape = analyze_snippet(TS_BINARY_SEARCH_SNIPPET, "typescript")
    source = ts_fixture("ts_binary_search")

    assert "bisectLeft" in names(isolate(source, shape, ["leftmost index"], language="typescript"))
    assert "insortRight" in names(isolate(source, shape, ["arrow"], language="typescript"))
    assert "recursiveBisect" in names(isolate(source, shape, ["recursion"], language="typescript"))
    assert "loadSortedItems" in names(isolate(source, shape, ["async"], language="typescript"))
    assert "iterPairs" in names(isolate(source, shape, ["generator"], language="typescript"))


def test_ts_isolate_handles_tsx_path_dispatch_and_unparseable_source() -> None:
    tsx_snippet = analyze_snippet(
        "export function SimpleList(items: string[]) {\n"
        "  const clean = items.filter(Boolean);\n"
        "  return (\n"
        "    <ul>\n"
        "      {clean.map((x) => <li>{x}</li>)}\n"
        "    </ul>\n"
        "  );\n"
        "}\n",
        "typescript",
    )
    isolation = isolate(
        ts_fixture("ts_component", ext="tsx"),
        tsx_snippet,
        ["filtered"],
        language="typescript",
        path="src/components/RankList.tsx",
    )

    assert names(isolation) == ["RankList"]
    assert isolation.subtrees[0].kind == "function_declaration"

    with pytest.raises(UnparseableSource, match="not valid TypeScript"):
        isolate(ts_fixture("ts_broken"), tsx_snippet, ["sort"], language="typescript")


def test_length_hard_cap_drops_python_subtrees_over_80_lines() -> None:
    assert MAX_SUBTREE_LINES == 80
    snippet_source = (
        "def target(items):\n"
        + "".join(f"    step_{i} = items\n" for i in range(28))
        + "    return items\n"
    )
    snippet = analyze_snippet(snippet_source)
    assert snippet.lines == 30

    # 30 * 4.0 = 120, asi que solo el techo duro de 80 lineas rechaza exceeds_cap
    fits_cap = (
        "def fits_cap(items):\n"
        + "".join(f"    line_{i} = items\n" for i in range(78))
        + "    return items\n"
    )
    exceeds_cap = (
        "def exceeds_cap(items):\n"
        + "".join(f"    line_{i} = items\n" for i in range(79))
        + "    return items\n"
    )
    isolation = isolate(f"{fits_cap}\n{exceeds_cap}", snippet, ["items"])

    assert names(isolation) == ["fits_cap"]
    assert isolation.rejected["length"] == 1


def test_length_hard_cap_drops_typescript_subtrees_over_80_lines() -> None:
    assert MAX_SUBTREE_LINES == 80
    snippet_source = (
        "export function target(items: number[]): number[] {\n"
        + "".join(f"  const step{i} = items;\n" for i in range(27))
        + "  return items;\n"
        + "}\n"
    )
    snippet = analyze_snippet(snippet_source, "typescript")
    assert snippet.lines == 30

    # 30 * 4.0 = 120, asi que solo el techo duro de 80 lineas rechaza exceedsCap
    fits_cap = (
        "export function fitsCap(items: number[]): number[] {\n"
        + "".join(f"  const line{i} = items;\n" for i in range(77))
        + "  return items;\n"
        + "}\n"
    )
    exceeds_cap = (
        "export function exceedsCap(items: number[]): number[] {\n"
        + "".join(f"  const line{i} = items;\n" for i in range(78))
        + "  return items;\n"
        + "}\n"
    )
    isolation = isolate(f"{fits_cap}\n{exceeds_cap}", snippet, ["items"], language="typescript")

    assert names(isolation) == ["fitsCap"]
    assert isolation.rejected["length"] == 1
