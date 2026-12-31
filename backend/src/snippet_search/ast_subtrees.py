"""Etapa de AST (#20, #63): parsea el snippet y los archivos candidatos, aisla
los subarboles que se pueden comparar y poda el resto.

Criterios de docs/research/multiple-snippet-sorting-solution.md, en el orden en
que se aplican (del mas barato al mas caro):

- A: la raiz del subarbol es de la misma categoria que el snippet (funcion o
  clase) y esta en el nivel de arriba. Las funciones anidadas quedan afuera.
- C: el subarbol es completo: nombre, parametros y un cuerpo que hace algo.
- B: el subarbol contiene al menos una de las anclas (tags de #4 y #7).
- Largo: ni mucho mas largo ni mucho mas corto que el snippet.

Soporta Python (`tree-sitter-python`) y TypeScript/TSX (`tree-sitter-typescript`).
No calcula similitud estructural: eso lo mide #18 antes de construirlo.
"""

from __future__ import annotations

import keyword
import re
import textwrap
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Final

import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

from .ast_grep_tags import GENERIC_NAMES, MIN_TAG_LENGTH, TS_GENERIC_NAMES, TS_KEYWORDS

CATEGORY_FUNCTION: Final = "function"
CATEGORY_CLASS: Final = "class"

FUNCTION_NODE: Final = "function_definition"
CLASS_NODE: Final = "class_definition"

TS_CLASS_NODES: Final = frozenset({"class_declaration", "abstract_class_declaration"})
TS_FUNC_DECL_NODES: Final = frozenset(
    {"function_declaration", "generator_function_declaration"}
)
TS_FUNC_VALUE_NODES: Final = frozenset(
    {"arrow_function", "function_expression", "generator_function"}
)
TS_IDENTIFIER_NODES: Final = frozenset(
    {
        "identifier",
        "property_identifier",
        "type_identifier",
        "shorthand_property_identifier",
        "shorthand_property_identifier_pattern",
    }
)

# Poda por largo, en lineas no vacias y relativa al snippet: con 4x, un snippet
# de 8 lineas deja pasar subarboles de 2 a 32 lineas. Techo duro en 80 lineas
# para alinear con el corte de 1024 tokens de CodeRankEmbed (p90 ~13.1-13.7
# tokens/linea -> ~75-78 lineas en docs/research/ranker-verificacion.md; estudio
# de intervalos proporcionales y scripts >1024 tokens en #66)
MIN_LENGTH_RATIO: Final = 0.25
MAX_LENGTH_RATIO: Final = 4.0
MAX_SUBTREE_LINES: Final = 80

# Construcciones que un tag puede nombrar aunque no sean identificadores
# ('lambda' es tag de #4; 'comprehension' o 'generator', del LLM)
CONSTRUCT_WORDS: Final = {
    "lambda": "lambda",
    "list_comprehension": "comprehension",
    "dictionary_comprehension": "comprehension",
    "set_comprehension": "comprehension",
    "generator_expression": "generator",
    "yield": "generator",
    "await": "async",
    "decorator": "decorator",
}
TS_CONSTRUCT_WORDS: Final = {
    "arrow_function": "arrow",
    "await_expression": "async",
    "generator_function_declaration": "generator",
    "generator_function": "generator",
    "yield_expression": "generator",
    "decorator": "decorator",
}
RECURSION_WORDS: Final = ("recursion", "recursive")

# Palabras que no sirven de ancla: genericas o keywords que no nombran una construccion
STOP_WORDS: Final = GENERIC_NAMES | (
    frozenset(keyword.kwlist) - frozenset(CONSTRUCT_WORDS.values())
)
TS_STOP_WORDS: Final = TS_GENERIC_NAMES | (
    TS_KEYWORDS - frozenset(TS_CONSTRUCT_WORDS.values())
)
_STOP_WORDS_BY_LANGUAGE: Final = {
    "python": STOP_WORDS,
    "typescript": TS_STOP_WORDS,
}

# 'sort_dictionary' -> sort, dictionary; 'HTTPServer' -> http, server
WORD_PATTERN = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_STUB_ERROR_PATTERN = re.compile(r"\b(?:new\s+)?(?:NotImplementedError|Error)\s*\(")

_PY_LANGUAGE = Language(tree_sitter_python.language())
_TS_LANGUAGE = Language(tree_sitter_typescript.language_typescript())
_TSX_LANGUAGE = Language(tree_sitter_typescript.language_tsx())
_PARSERS: Final = {
    "python": Parser(_PY_LANGUAGE),
    "typescript": Parser(_TS_LANGUAGE),
    "tsx": Parser(_TSX_LANGUAGE),
}
_PARSER = _PARSERS["python"]


class UnparseableSource(Exception):
    """El archivo no es codigo valido del lenguaje pedido: se saltea entero."""


@dataclass(frozen=True)
class SnippetShape:
    """Lo que la etapa necesita saber del snippet pegado."""

    category: str
    # True si el snippet no tenia def ni class y se asumio funcion
    fallback: bool
    lines: int


@dataclass(frozen=True)
class Subtree:
    """Un candidato (b) para la etapa de embeddings.

    `code` es lo que se embebe. El resto ubica al subarbol en su archivo: lineas
    1-based e inclusivas, y la clase que lo contiene si es un metodo.
    """

    code: str
    kind: str
    name: str
    parent: str | None
    start_line: int
    end_line: int
    # Los tags que encontro el criterio B, en el orden en que llegaron
    anchors: tuple[str, ...]


@dataclass(frozen=True)
class Isolation:
    subtrees: tuple[Subtree, ...]
    # Cuantos subarboles descarto cada criterio
    rejected: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class _TsCandidate:
    """Metadata de una definicion TypeScript/TSX encontrada por Criterio A."""

    node: Node
    extract_node: Node
    wrapper: Node | None
    enclosing: tuple[tuple[str, str], ...]  # (node_kind, name)
    name: str
    kind: str
    is_class: bool
    is_arrow_or_expr: bool


def _parse(
    source: str,
    language: str,
    *,
    path: str | None = None,
    allow_tsx_fallback: bool = False,
) -> Node:
    normalized = language.strip().lower()
    encoded = source.encode("utf-8")
    if normalized == "typescript":
        if path and path.lower().endswith(".tsx"):
            return _PARSERS["tsx"].parse(encoded).root_node
        root = _PARSERS["typescript"].parse(encoded).root_node
        if allow_tsx_fallback and root.has_error:
            tsx_root = _PARSERS["tsx"].parse(encoded).root_node
            if not tsx_root.has_error:
                return tsx_root
        return root
    return _PARSER.parse(encoded).root_node


def analyze_snippet(source: str, language: str = "python") -> SnippetShape:
    """Parsea el snippet y decide su categoria por la primera definicion de arriba."""
    normalized = language.strip().lower()
    code = textwrap.dedent(source)
    lines = _count_lines(code)
    if normalized == "typescript":
        return _analyze_ts_snippet(code, lines)

    root = _parse(code, "python")
    for node, enclosing in _definitions(root):
        if not enclosing:
            category = CATEGORY_CLASS if node.type == CLASS_NODE else CATEGORY_FUNCTION
            return SnippetShape(category=category, fallback=False, lines=lines)

    # Sentencias sueltas: viven dentro de alguna funcion del candidato, asi que
    # se compara contra funciones
    return SnippetShape(category=CATEGORY_FUNCTION, fallback=True, lines=lines)


def _analyze_ts_snippet(code: str, lines: int) -> SnippetShape:
    root = _parse(code, "typescript", allow_tsx_fallback=True)
    for item in _definitions_ts(root):
        if not item.enclosing:
            category = CATEGORY_CLASS if item.is_class else CATEGORY_FUNCTION
            return SnippetShape(category=category, fallback=False, lines=lines)

    # Un metodo de clase pegado suelto (ej. 'async fetch(id: string) { ... }') no parsea
    # a nivel de modulo, pero si envuelto en una clase dummy
    if root.has_error:
        wrapped = _parse(f"class _Snippet {{\n{code}\n}}", "typescript", allow_tsx_fallback=True)
        if not wrapped.has_error:
            for item in _definitions_ts(wrapped):
                if len(item.enclosing) == 1 and item.enclosing[0][0] == "class":
                    return SnippetShape(category=CATEGORY_FUNCTION, fallback=False, lines=lines)

    return SnippetShape(category=CATEGORY_FUNCTION, fallback=True, lines=lines)


def isolate(
    source: str,
    snippet: SnippetShape,
    anchors: Iterable[str],
    language: str = "python",
    *,
    path: str | None = None,
) -> Isolation:
    """Los subarboles de un archivo candidato que pasan A, C, B y el largo.

    Un archivo sin sobrevivientes da un Isolation vacio; uno que no parsea
    levanta UnparseableSource.
    """
    normalized = language.strip().lower()
    root = _parse(
        source,
        normalized,
        path=path,
        allow_tsx_fallback=(normalized == "typescript" and path is None),
    )
    if root.has_error:
        line = _first_error_line(root)
        label = "TypeScript" if normalized == "typescript" else "Python"
        raise UnparseableSource(f"syntax error at line {line}: not valid {label}")

    lines = source.split("\n")
    anchor_words = _anchor_words(anchors, normalized)

    if normalized == "typescript":
        return _isolate_ts(root, lines, snippet, anchor_words)

    subtrees: list[Subtree] = []
    rejected = {"A": 0, "C": 0, "B": 0, "length": 0}

    for node, enclosing, name, found, code in _pruning(
        root, lines, snippet, anchor_words, rejected
    ):
        parent = _name(enclosing[-1]) if enclosing else None
        subtrees.append(
            Subtree(
                code=code,
                kind=node.type,
                name=name,
                parent=parent,
                start_line=node.start_point.row + 1,
                end_line=node.end_point.row + 1,
                anchors=found,
            )
        )

    return Isolation(subtrees=tuple(subtrees), rejected=rejected)


def _isolate_ts(
    root: Node,
    lines: list[str],
    snippet: SnippetShape,
    anchor_words: tuple[tuple[str, frozenset[str]], ...],
) -> Isolation:
    min_lines = snippet.lines * MIN_LENGTH_RATIO
    max_lines = min(snippet.lines * MAX_LENGTH_RATIO, MAX_SUBTREE_LINES)
    subtrees: list[Subtree] = []
    rejected = {"A": 0, "C": 0, "B": 0, "length": 0}

    for item in _definitions_ts(root):
        if snippet.category == CATEGORY_FUNCTION and item.is_class and not item.enclosing:
            continue
        if not _is_candidate_ts(item, snippet.category):
            rejected["A"] += 1
            continue
        if not _is_complete_ts(item):
            rejected["C"] += 1
            continue

        found = _matching_anchors(anchor_words, _vocabulary_ts(item))
        if anchor_words and not found:
            rejected["B"] += 1
            continue

        start, end = item.extract_node.start_point.row, item.extract_node.end_point.row
        code = textwrap.dedent("\n".join(lines[start : end + 1]))
        if not min_lines <= _count_lines(code) <= max_lines:
            rejected["length"] += 1
            continue

        parent = item.enclosing[-1][1] if item.enclosing else None
        subtrees.append(
            Subtree(
                code=code,
                kind=item.kind,
                name=item.name,
                parent=parent,
                start_line=start + 1,
                end_line=end + 1,
                anchors=found,
            )
        )

    return Isolation(subtrees=tuple(subtrees), rejected=rejected)


def _pruning(
    root: Node,
    lines: list[str],
    snippet: SnippetShape,
    anchor_words: tuple[tuple[str, frozenset[str]], ...],
    rejected: dict[str, int],
) -> Iterator[tuple[Node, tuple[Node, ...], str, tuple[str, ...], str]]:
    """Las definiciones del archivo que sobreviven la poda, con su nombre, las
    anclas que encontro B y el codigo recortado.

    Cada descarte suma uno en `rejected`, bajo la clave del criterio que lo corto.
    """
    min_lines = snippet.lines * MIN_LENGTH_RATIO
    max_lines = min(snippet.lines * MAX_LENGTH_RATIO, MAX_SUBTREE_LINES)

    for node, enclosing in _definitions(root):
        # Contenedor: buscando funciones, una clase de arriba no se compara pero
        # sus metodos si. Se saltea sin contarla como descarte
        if _is_container(node, enclosing, snippet.category):
            continue

        # A: la raiz es de la misma categoria que el snippet y esta arriba
        # (funcion del modulo o metodo de una clase del modulo). Las anidadas
        # quedan afuera
        if not _is_candidate(node, enclosing, snippet.category):
            rejected["A"] += 1
            continue

        # C: esta completa, con nombre, parametros y un cuerpo que hace algo. Un
        # stub (pass, ..., solo docstring o NotImplementedError) no tiene
        # comportamiento que comparar
        if not _is_complete(node):
            rejected["C"] += 1
            continue

        # B: contiene todas las palabras de al menos un tag, buscadas en
        # identificadores, comentarios, docstring y construcciones. Si ningun
        # tag dejo palabras utiles, no se filtra por anclas
        name = _name(node)
        found = _matching_anchors(anchor_words, _vocabulary(node, name))
        if anchor_words and not found:
            rejected["B"] += 1
            continue

        # Largo: las lineas no vacias quedan entre MIN_LENGTH_RATIO y
        # MAX_LENGTH_RATIO veces las del snippet, con techo duro MAX_SUBTREE_LINES
        start, end = node.start_point.row, node.end_point.row
        code = textwrap.dedent("\n".join(lines[start : end + 1]))
        if not min_lines <= _count_lines(code) <= max_lines:
            rejected["length"] += 1
            continue

        yield node, enclosing, name, found, code


# --- interno -------------------------------------------------------------


def _definitions(root: Node) -> Iterator[tuple[Node, tuple[Node, ...]]]:
    """Cada def/class del arbol en orden, con las definiciones que la contienen.

    Los if/try del modulo no cuentan como nivel: un def adentro de un
    'if TYPE_CHECKING:' sigue siendo de arriba. Iterativo, como _walk.
    """
    stack: list[tuple[Node, tuple[Node, ...]]] = [(root, ())]
    while stack:
        node, enclosing = stack.pop()
        inner = enclosing
        if node.type == "decorated_definition":
            node = node.child_by_field_name("definition") or node
        if node.type in (FUNCTION_NODE, CLASS_NODE):
            yield node, enclosing
            inner = (*enclosing, node)
        stack.extend((child, inner) for child in reversed(node.named_children))


def _is_container(node: Node, enclosing: tuple[Node, ...], category: str) -> bool:
    # Buscando funciones, una clase de arriba no es candidata pero sus metodos si
    return category == CATEGORY_FUNCTION and node.type == CLASS_NODE and not enclosing


def _is_candidate(node: Node, enclosing: tuple[Node, ...], category: str) -> bool:
    """Criterio A."""
    if category == CATEGORY_CLASS:
        return node.type == CLASS_NODE and not enclosing
    if node.type != FUNCTION_NODE:
        return False
    # Funcion de arriba, o metodo de una clase de arriba
    return not enclosing or (len(enclosing) == 1 and enclosing[0].type == CLASS_NODE)


def _is_complete(node: Node) -> bool:
    """Criterio C. Un stub (docstring, pass, ... o NotImplementedError) no tiene
    comportamiento que comparar."""
    body = node.child_by_field_name("body")
    if body is None or node.child_by_field_name("name") is None:
        return False
    if node.type == FUNCTION_NODE and node.child_by_field_name("parameters") is None:
        return False
    return any(not _is_placeholder(statement) for statement in body.named_children)


def _is_placeholder(statement: Node) -> bool:
    if statement.type in ("comment", "pass_statement"):
        return True
    if statement.type == "expression_statement" and statement.named_child_count == 1:
        return statement.named_children[0].type in ("string", "ellipsis")
    if statement.type == "raise_statement":
        return b"NotImplementedError" in (statement.text or b"")
    return False


def _vocabulary(node: Node, name: str) -> frozenset[str]:
    """Las palabras contra las que se buscan las anclas: identificadores,
    comentarios, el docstring y las construcciones que aparecen."""
    words = set(_split(_docstring(node)))
    for current in _walk(node):
        if current.type in ("identifier", "comment"):
            words.update(_split(_text(current)))
        elif current.type in CONSTRUCT_WORDS:
            words.add(CONSTRUCT_WORDS[current.type])
        elif current.type == "call" and _callee(current) == name:
            words.update(RECURSION_WORDS)
    return frozenset(words)


def _definitions_ts(root: Node) -> Iterator[_TsCandidate]:
    """Recorre iterativamente clases, funciones, arrows y metodos TypeScript/TSX."""
    stack: list[tuple[Node, tuple[tuple[str, str], ...], Node | None]] = [(root, (), None)]
    while stack:
        node, enclosing, wrapper = stack.pop()
        node_type = node.type

        if node_type == "export_statement":
            stack.extend(
                (child, enclosing, node)
                for child in reversed(node.named_children)
                if child.type != "decorator"
            )
            continue

        if node_type in TS_CLASS_NODES:
            name = _name(node)
            yield _TsCandidate(
                node=node,
                extract_node=node,
                wrapper=wrapper,
                enclosing=enclosing,
                name=name,
                kind="class_declaration",
                is_class=True,
                is_arrow_or_expr=False,
            )
            inner = (*enclosing, ("class", name))
            stack.extend((child, inner, None) for child in reversed(node.named_children))
            continue

        if node_type in TS_FUNC_DECL_NODES:
            name = _name(node)
            yield _TsCandidate(
                node=node,
                extract_node=node,
                wrapper=wrapper,
                enclosing=enclosing,
                name=name,
                kind=node_type,
                is_class=False,
                is_arrow_or_expr=False,
            )
            inner = (*enclosing, ("function", name))
            stack.extend((child, inner, None) for child in reversed(node.named_children))
            continue

        if node_type == "method_definition":
            name = _name(node)
            yield _TsCandidate(
                node=node,
                extract_node=node,
                wrapper=wrapper,
                enclosing=enclosing,
                name=name,
                kind=node_type,
                is_class=False,
                is_arrow_or_expr=False,
            )
            inner = (*enclosing, ("function", name))
            stack.extend((child, inner, None) for child in reversed(node.named_children))
            continue

        if node_type == "public_field_definition":
            value = node.child_by_field_name("value")
            if value is not None and value.type in TS_FUNC_VALUE_NODES:
                name = _name(node)
                yield _TsCandidate(
                    node=value,
                    extract_node=node,
                    wrapper=wrapper,
                    enclosing=enclosing,
                    name=name,
                    kind=value.type,
                    is_class=False,
                    is_arrow_or_expr=True,
                )
                inner = (*enclosing, ("function", name))
                stack.extend((child, inner, None) for child in reversed(value.named_children))
                continue

        if node_type in ("lexical_declaration", "variable_declaration"):
            declarators = [c for c in node.named_children if c.type == "variable_declarator"]
            single = len(declarators) == 1
            items: list[tuple[_TsCandidate, Node, tuple[tuple[str, str], ...]]] = []
            for declarator in declarators:
                value = declarator.child_by_field_name("value")
                name_node = declarator.child_by_field_name("name")
                if (
                    value is not None
                    and value.type in TS_FUNC_VALUE_NODES
                    and name_node is not None
                    and name_node.type == "identifier"
                ):
                    name = _text(name_node)
                    cand = _TsCandidate(
                        node=value,
                        extract_node=node if single else declarator,
                        wrapper=wrapper,
                        enclosing=enclosing,
                        name=name,
                        kind=value.type,
                        is_class=False,
                        is_arrow_or_expr=True,
                    )
                    items.append((cand, value, (*enclosing, ("function", name))))
                else:
                    stack.append((declarator, enclosing, None))
            for cand, value, inner in items:
                yield cand
                yield from _definitions_ts_inside(value, inner)
            continue

        stack.extend((child, enclosing, None) for child in reversed(node.named_children))


def _definitions_ts_inside(
    root: Node, enclosing: tuple[tuple[str, str], ...]
) -> Iterator[_TsCandidate]:
    """Recorre definiciones anidadas dentro de una arrow/function expression."""
    for child in root.named_children:
        for nested in _definitions_ts(child):
            yield _TsCandidate(
                node=nested.node,
                extract_node=nested.extract_node,
                wrapper=nested.wrapper,
                enclosing=(*enclosing, *nested.enclosing),
                name=nested.name,
                kind=nested.kind,
                is_class=nested.is_class,
                is_arrow_or_expr=nested.is_arrow_or_expr,
            )


def _is_candidate_ts(item: _TsCandidate, category: str) -> bool:
    if category == CATEGORY_CLASS:
        return item.is_class and not item.enclosing
    if item.is_class:
        return False
    return not item.enclosing or (
        len(item.enclosing) == 1 and item.enclosing[0][0] == "class"
    )


def _is_complete_ts(item: _TsCandidate) -> bool:
    if not item.name:
        return False
    if item.is_class:
        body = item.node.child_by_field_name("body")
        if body is None:
            return False
        for member in body.named_children:
            if member.type in (
                "comment",
                "decorator",
                "abstract_method_signature",
                "abstract_public_field_definition",
                "method_signature",
                "index_signature",
            ):
                continue
            if member.type == "method_definition":
                method_item = _TsCandidate(
                    node=member,
                    extract_node=member,
                    wrapper=None,
                    enclosing=(("class", item.name),),
                    name=_name(member),
                    kind=member.type,
                    is_class=False,
                    is_arrow_or_expr=False,
                )
                if _is_complete_ts(method_item):
                    return True
                continue
            return True
        return False

    has_params = (
        item.node.child_by_field_name("parameters") is not None
        or item.node.child_by_field_name("parameter") is not None
    )
    if not has_params:
        return False

    body = item.node.child_by_field_name("body")
    if body is None:
        return False
    if body.type != "statement_block":
        # Arrow concisa: 'x => x * 2' es completa; '() => undefined' o throw no
        if body.type in ("undefined", "throw_statement"):
            return False
        return True

    statements = [
        stmt for stmt in body.named_children if stmt.type not in ("comment", "empty_statement")
    ]
    if not statements:
        return False
    if len(statements) == 1 and statements[0].type == "throw_statement":
        return not _STUB_ERROR_PATTERN.search(_text(statements[0]))
    return True


def _vocabulary_ts(item: _TsCandidate) -> frozenset[str]:
    words: set[str] = set(_split(item.name))
    # JSDoc, comentarios o decoradores adyacentes justo arriba del nodo o de su `export`
    anchor = item.wrapper if item.wrapper is not None else item.extract_node
    prev = anchor.prev_named_sibling
    while prev is not None and prev.type in ("comment", "decorator"):
        if prev.type == "comment":
            words.update(_split(_text(prev)))
        else:
            words.add("decorator")
        prev = prev.prev_named_sibling
    for child in anchor.named_children:
        if child.type == "decorator":
            words.add("decorator")

    for current in _walk(item.extract_node):
        if current.type in TS_IDENTIFIER_NODES or current.type == "comment":
            words.update(_split(_text(current)))
        elif current.type in TS_CONSTRUCT_WORDS:
            words.add(TS_CONSTRUCT_WORDS[current.type])
        elif current.type == "async":
            words.add("async")
        elif current.type == "call_expression" and _ts_callee(current) == item.name:
            words.update(RECURSION_WORDS)

    return frozenset(words)


def _ts_callee(call: Node) -> str | None:
    function = call.child_by_field_name("function")
    if function is None:
        return None
    if function.type == "identifier":
        return _text(function)
    if function.type == "member_expression":
        obj = function.child_by_field_name("object")
        prop = function.child_by_field_name("property")
        if obj is not None and obj.type == "this" and prop is not None:
            return _text(prop)
    return None


def _anchor_words(
    anchors: Iterable[str], language: str = "python"
) -> tuple[tuple[str, frozenset[str]], ...]:
    """Cada tag con las palabras que tiene que encontrar. Un tag sin palabras utiles se descarta."""
    stop_words = _STOP_WORDS_BY_LANGUAGE.get(language.strip().lower(), STOP_WORDS)
    result: dict[str, frozenset[str]] = {}
    for tag in anchors:
        words = frozenset(
            word for word in _split(tag) if len(word) >= MIN_TAG_LENGTH and word not in stop_words
        )
        if words and tag not in result:
            result[tag] = words
    return tuple(result.items())


def _matching_anchors(
    anchors: tuple[tuple[str, frozenset[str]], ...], vocabulary: frozenset[str]
) -> tuple[str, ...]:
    # Un tag de varias palabras ('binary search') matchea si estan todas
    return tuple(tag for tag, words in anchors if words <= vocabulary)


def _callee(call: Node) -> str | None:
    function = call.child_by_field_name("function")
    if function is not None and function.type == "attribute":
        function = function.child_by_field_name("attribute")
    return _text(function) if function is not None and function.type == "identifier" else None


def _first_error_line(root: Node) -> int:
    for current in _walk(root):
        if current.is_error or current.is_missing:
            return current.start_point.row + 1
    return root.start_point.row + 1


def _docstring(node: Node) -> str:
    body = node.child_by_field_name("body")
    first = body.named_children[0] if body is not None and body.named_children else None
    if first is not None and first.type == "expression_statement" and first.named_child_count == 1:
        if first.named_children[0].type == "string":
            return _text(first)
    return ""


def _walk(node: Node) -> Iterator[Node]:
    # Iterativo: una cadena larga de 'a + b + ...' arma un arbol mas hondo que
    # el limite de recursion de Python
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _name(node: Node) -> str:
    name = node.child_by_field_name("name")
    return _text(name) if name is not None else ""


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def _split(text: str) -> list[str]:
    return [word.lower() for word in WORD_PATTERN.findall(text)]


def _count_lines(code: str) -> int:
    return sum(1 for line in code.split("\n") if line.strip())
