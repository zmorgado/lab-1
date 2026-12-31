"""Extraccion de tags de un snippet, estilo grep (#4, #63).

Etapa 1. Port de docs/research/generacion-de-tags-query.py: saca candidatos en
tres niveles (APIs, estructuras, palabras de dominio). Armar la query con ellos
es de query.py, que los toma en ese orden para que al truncar queden los mejores.

En Python los saca de `ast` (con fallback regex si no parsea) y lee comentarios
con `tokenize`. En TypeScript usa `tree-sitter-typescript` (con fallback a TSX
y luego regex si tampoco parsea) y lee comentarios JSDoc / `//` / `/* */` desde
el propio arbol.
"""

from __future__ import annotations

import ast
import io
import keyword
import re
import textwrap
import tokenize
from collections.abc import Container, Iterable
from dataclasses import dataclass

# Lenguajes soportados por Stage 1 y Stage 4
SUPPORTED_LANGUAGES = frozenset({"python", "typescript"})

# Aparecen en cualquier snippet, asi que no ayudan a encontrar este. Los
# builtins con mas senal ('sorted', 'map', 'open') quedan afuera de la lista
GENERIC_NAMES = frozenset(
    {
        "self", "cls", "args", "kwargs",
        "print", "len", "range", "super", "isinstance", "type", "object",
        "str", "int", "float", "bool", "list", "dict", "set", "tuple",
        "enumerate", "zip",
    }
)
# Sin las soft keywords: 'match' o 'case' tambien son nombres validos ('re.match(')
IGNORED_IDENTIFIERS = GENERIC_NAMES | frozenset(keyword.kwlist)

# search/code matchea por trigramas: un nombre mas corto no filtra nada
MIN_TAG_LENGTH = 3

# Exige la forma completa del import: una linea de docstring que empieza con
# 'from' o 'import' es prosa, no un modulo
IMPORT_PATTERN = re.compile(
    r"^\s*(?:from\s+([A-Za-z_]\w*)[\w.]*\s+import\b"
    r"|import\s+([A-Za-z_]\w*)[\w.]*(?:\s+as\s+\w+)?[ \t\r]*(?:[,;#]|$))",
    re.MULTILINE,
)
# El grupo opcional atrapa 'def'/'class' para descartar declaraciones:
# 'def rank(' declara, 'sorted(' invoca
CALL_PATTERN = re.compile(r"(\b(?:def|class)\s+)?\b([A-Za-z_]\w*)\s*\(")
DEFINITION_PATTERN = re.compile(
    r"^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)", re.MULTILINE
)
LAMBDA_PATTERN = re.compile(r"\blambda\b")
DOCSTRING_PATTERN = re.compile('"""(.*?)"""|\'\'\'(.*?)\'\'\'', re.DOTALL)
DOMAIN_WORD_PATTERN = re.compile(r"\b[A-Za-z]{4,}\b")
# Un comentario aporta como un docstring: sus primeras palabras
DOMAIN_WORDS_PER_DOCSTRING = 3

# Comentarios que no son prosa: shebang, codificacion, y lo que leen linters y
# type checkers. Sus palabras ('noqa', 'ignore') no buscan nada
COMMENT_DIRECTIVE_PATTERN = re.compile(
    r"#\s*(?:!|-\*-|coding[:=]|noqa\b|nosec\b|(?:type|pragma|fmt|pylint|mypy|isort|ruff)\s*:)",
    re.IGNORECASE,
)
# De un 'TODO: ...' queda lo que dice, sin la marca
COMMENT_MARKERS = frozenset({"todo", "fixme", "hack"})

# Directivas de preprocesador C/C++ o apertura de PHP (en Python '#include' pasa como comentario)
PREPROCESSOR_FOREIGN_PATTERN = re.compile(
    r"(?m)^\s*#\s*include\s*[<\"][^>\"\n]+[>\"]|<\?php\b"
)

# Keywords y nombres genericos de TypeScript/JavaScript sin senal discriminativa.
# Se preservan APIs utiles como map, filter, reduce, sort, find, Set, Map, fetch, URL, etc.
TS_KEYWORDS = frozenset(
    {
        "const", "let", "var", "function", "return", "async", "await",
        "export", "import", "from", "default", "class", "extends", "implements",
        "interface", "type", "enum", "namespace", "public", "private",
        "protected", "readonly", "abstract", "static", "new", "this", "super",
        "typeof", "keyof", "infer", "instanceof", "void", "null", "undefined",
        "true", "false", "try", "catch", "finally", "throw", "switch", "case",
        "break", "continue", "while", "for", "else", "yield", "declare",
        "module", "satisfies", "asserts", "unknown", "never", "any", "string",
        "number", "boolean", "bigint", "symbol", "object", "constructor",
        "override", "get", "set", "as", "in", "of",
    }
)
TS_GENERIC_NAMES = frozenset(
    {
        "console", "log", "warn", "error", "info", "debug",
        "Array", "Object", "String", "Number", "Boolean", "Promise", "Error",
        "length", "toString", "valueOf", "push", "pop", "shift", "unshift",
        "keys", "values", "entries", "forEach", "indexOf", "includes",
        "join", "split", "trim", "slice", "concat", "hasOwnProperty", "then",
        "catch",
    }
)
TS_IGNORED_IDENTIFIERS = TS_GENERIC_NAMES | TS_KEYWORDS

TS_COMMENT_DIRECTIVE_PATTERN = re.compile(
    r"^\s*(?:///?|/\*+)\s*(?:"
    r"@ts-(?:ignore|expect-error|nocheck)\b"
    r"|eslint-(?:disable|enable)\b"
    r"|prettier-ignore\b"
    r"|<\s*reference\b"
    r"|(?:istanbul|c8|v8)\s+ignore\b"
    r")",
    re.IGNORECASE,
)
TS_JSDOC_TAG_PATTERN = re.compile(
    r"@(?:param|returns?|type|template|throws|deprecated|example|see|override"
    r"|readonly|typedef|callback|property|default|public|private|protected)\b",
    re.IGNORECASE,
)

# Strings (incluidos template literals) y comentarios de TS/JS para limpiar antes de regex
TS_STRING_OR_COMMENT_PATTERN = re.compile(
    r"`(?:\\.|[^`\\])*`?"
    r'|"(?:\\.|[^"\\\n])*"?'
    r"|'(?:\\.|[^'\\\n])*'?"
    r"|/\*[\s\S]*?(?:\*/|$)"
    r"|//[^\n]*"
)
TS_COMMENT_PATTERN = re.compile(r"/\*[\s\S]*?\*/|//[^\n]*")
TS_IMPORT_PATTERN = re.compile(
    r"""(?:^\s*(?:import|export)\s+(?:type\s+)?(?:[\s\S]*?\s+from\s+)?['"]([^'"]+)['"]"""
    r"""|\brequire\s*\(\s*['"]([^'"]+)['"]\s*\))""",
    re.MULTILINE,
)
TS_DEFINITION_PATTERN = re.compile(
    r"(?m)^\s*(?:export\s+(?:default\s+)?)?"
    r"(?:(?:abstract\s+)?class|async\s+function\*?|function\*?|interface|type|enum)\s+"
    r"([A-Za-z_$][\w$]*)"
    r"|^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=\n]+)?=\s*"
    r"(?:async\s+)?(?:function\*?\b|\([^)\n]*\)\s*(?::[^=\n]+)?=>|[A-Za-z_$][\w$]*\s*=>)"
)
TS_CALL_PATTERN = re.compile(r"(\b(?:function|class|new)\s+)?\b([A-Za-z_$][\w$]*)\s*\(")
TS_NEW_PATTERN = re.compile(r"\bnew\s+([A-Za-z_$][\w$]*)\s*[<(]")

# Sintaxis inequívoca de otros lenguajes cuando el snippet no parsea como TS/TSX.
# No incluye modificadores validos de TS (public/private/protected/abstract/namespace/enum)
# para no rechazar metodos de clase pegados sueltos.
NON_TS_LANGUAGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # C/C++ preprocessor y PHP
    re.compile(r"(?m)^\s*#\s*include\s*[<\"][^>\"\n]+[>\"]|<\?php\b"),
    # Python
    re.compile(
        r"(?m)^\s*(?:async\s+)?def\s+[A-Za-z_]\w*\s*\([^)]*\)\s*(?:->[^:\n]+)?:\s*(?:#.*)?$"
    ),
    re.compile(r"(?m)^\s*elif\b.*:"),
    re.compile(r"(?m)^\s*except\b.*:"),
    re.compile(r"(?m)^\s*from\s+[A-Za-z_][\w.]*\s+import\s+[A-Za-z_*]"),
    # Go
    re.compile(r"(?m)^\s*package\s+[A-Za-z_]\w*\s*$"),
    re.compile(r"(?m)^\s*func\s+(?:\([^)]*\)\s*)?[A-Za-z_]\w*\s*\("),
    # Rust
    re.compile(
        r"(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+|const\s+)*fn\s+[A-Za-z_]\w*\s*[<(]"
    ),
    re.compile(r"\blet\s+mut\s+[A-Za-z_]"),
    re.compile(r"(?m)^\s*(?:pub\s+)?(?:struct|trait|impl)\b[^{;\n]*\{"),
    # C / C++
    re.compile(r"\bstd::[A-Za-z_]\w*"),
    re.compile(
        r"(?m)^\s*(?:static\s+|inline\s+|virtual\s+|constexpr\s+)*"
        r"(?:void|int|long|short|char|float|double|bool|auto|size_t|unsigned|signed)\s+"
        r"[*&]*[A-Za-z_]\w*\s*\([^;\n]*\)\s*\{"
    ),
    # Java / Kotlin
    re.compile(r"(?m)^\s*public\s+static\s+void\s+"),
    re.compile(r"\bSystem\.out\.print"),
    re.compile(r"(?m)^\s*(?:suspend\s+)?fun\s+[A-Za-z_]\w*\s*[<(]"),
    # Ruby
    re.compile(r"\bdo\s*\|[^|\n]+\|"),
    re.compile(
        r"(?ms)^\s*def\s+[A-Za-z_]\w*(?:\([^)\n]*\))?[ \t]*\r?$.*^\s*end[ \t]*\r?$"
    ),
    # SQL
    re.compile(r"(?ims)^\s*select\b[\s\S]+\bfrom\s+[A-Za-z_`\"\[][\w.]*"),
)

_TS_PARSERS: tuple | None = None


def _ts_parsers():
    """Carga perezosa de parsers TypeScript y TSX (evita overhead si solo se usa Python)."""
    global _TS_PARSERS
    if _TS_PARSERS is None:
        import tree_sitter_typescript
        from tree_sitter import Language, Parser

        _TS_PARSERS = (
            Parser(Language(tree_sitter_typescript.language_typescript())),
            Parser(Language(tree_sitter_typescript.language_tsx())),
        )
    return _TS_PARSERS


def _parse_ts_root(source: str):
    """Parsea con la gramatica TypeScript; si tiene error reintenta con TSX."""
    ts_parser, tsx_parser = _ts_parsers()
    encoded = source.encode("utf-8")
    root = ts_parser.parse(encoded).root_node
    if root.has_error:
        tsx_root = tsx_parser.parse(encoded).root_node
        if not tsx_root.has_error:
            return tsx_root
    return root


# En una sola pasada saca strings (incluidos los sin cerrar en un paste truncado) y
# comentarios '#' de Python, para que palabras dentro de docstrings o URLs ('https://...')
# nunca disparen los patrones de otros lenguajes
STRING_OR_COMMENT_PATTERN = re.compile(
    r'"""[\s\S]*?(?:"""|$)'
    r"|'''[\s\S]*?(?:'''|$)"
    r'|"(?:\\.|[^"\\\n])*"?'
    r"|'(?:\\.|[^'\\\n])*'?"
    r"|#[^\n]*"
)

# Sintaxis que no existe en Python, evaluada solo cuando `ast.parse` ya fallo
OTHER_LANGUAGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Comentarios C-family: '//' al inicio de linea (no division entera 'a // b') o '/* ...'
    re.compile(r"(?m)^\s*//"),
    re.compile(r"/\*"),
    # JavaScript / TypeScript
    re.compile(r"(?m)^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+[A-Za-z_$][\w$]*\s*\("),
    re.compile(r"(?m)^\s*(?:export\s+)?(?:const|let|var)\s+[A-Za-z_$[{]"),
    re.compile(r"=>\s*\{"),
    re.compile(r"(?m)^\s*(?:export\s+)?interface\s+[A-Za-z_]\w*\s*(?:<[^>]+>\s*)?\{"),
    # Go
    re.compile(r"(?m)^\s*package\s+[A-Za-z_]\w*\s*$"),
    re.compile(r"(?m)^\s*func\s+(?:\([^)]*\)\s*)?[A-Za-z_]\w*\s*\("),
    # Rust
    re.compile(r"(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+|const\s+)*fn\s+[A-Za-z_]\w*\s*[<(]"),
    re.compile(r"\blet\s+mut\s+[A-Za-z_]"),
    re.compile(r"(?m)^\s*(?:pub\s+)?(?:struct|enum|trait|impl)\b[^{;\n]*\{"),
    # Java / C# / Kotlin / Swift
    re.compile(
        r"(?m)^\s*(?:public|private|protected|internal)\s+"
        r"(?:static\s+|final\s+|abstract\s+|async\s+|override\s+)*"
        r"(?:class|interface|enum|record|struct|void|fun|func|[A-Za-z_][\w.<>\[\]?]*\s+[A-Za-z_]\w*\s*\()"
    ),
    re.compile(r"(?m)^\s*namespace\s+[A-Za-z_][\w.]*"),
    re.compile(r"(?m)^\s*(?:suspend\s+)?fun\s+[A-Za-z_]\w*\s*[<(]"),
    # C / C++
    re.compile(r"\bstd::[A-Za-z_]\w*"),
    re.compile(
        r"(?m)^\s*(?:static\s+|inline\s+|virtual\s+|constexpr\s+)*"
        r"(?:void|int|long|short|char|float|double|bool|auto|size_t|unsigned|signed)\s+"
        r"[*&]*[A-Za-z_]\w*\s*\([^;\n]*\)\s*\{"
    ),
    # Control de flujo con llaves en cualquier lenguaje C-family
    re.compile(r"(?m)^\s*(?:if|for|while|switch)\s*\([^)\n]*\)\s*\{"),
    re.compile(r"\}\s*else\b[^{;\n]*\{"),
    # Ruby ('do |x|' o 'def ...' sin ':' cerrado con 'end')
    re.compile(r"\bdo\s*\|[^|\n]+\|"),
    re.compile(r"(?ms)^\s*def\s+[A-Za-z_]\w*(?:\([^)\n]*\))?[ \t]*\r?$.*^\s*end[ \t]*\r?$"),
    # SQL
    re.compile(r"(?ims)^\s*select\b[\s\S]+\bfrom\s+[A-Za-z_`\"\[][\w.]*"),
)


@dataclass(frozen=True)
class Tiers:
    """Candidatos por nivel, cada uno en orden de aparicion."""

    apis: tuple[str, ...]
    structures: tuple[str, ...]
    domain: tuple[str, ...]
    # Las de `apis` que son modulos importados: la seleccion las pone al final (#22)
    imports: tuple[str, ...] = ()
    # True si el snippet no parseo y los saco el regex
    is_fallback: bool = False

    def ordered(self) -> tuple[str, ...]:
        """Todos los candidatos, nivel por nivel: el orden en que llenan la query."""
        return (*self.apis, *self.structures, *self.domain)


def looks_like_other_language(snippet: str, language: str = "python") -> bool:
    """Detecta de forma conservadora si un snippet no corresponde al lenguaje declarado.

    Nunca rechaza codigo valido del lenguaje pedido, y cuando falla el parseo
    ignora strings y comentarios para no dar falsos positivos.
    """
    if not snippet.strip():
        return False
    normalized = language.strip().lower()
    if normalized == "typescript":
        return _looks_like_other_than_typescript(snippet)
    dedented = textwrap.dedent(snippet)
    try:
        tree = ast.parse(dedented)
    except (SyntaxError, ValueError):
        if PREPROCESSOR_FOREIGN_PATTERN.search(dedented):
            return True
        stripped = STRING_OR_COMMENT_PATTERN.sub(" ", dedented)
        return any(pattern.search(stripped) for pattern in OTHER_LANGUAGE_PATTERNS)
    return not tree.body and bool(PREPROCESSOR_FOREIGN_PATTERN.search(dedented))


def _looks_like_other_than_typescript(snippet: str) -> bool:
    dedented = textwrap.dedent(snippet)
    root = _parse_ts_root(dedented)
    if not root.has_error:
        return False
    stripped = TS_STRING_OR_COMMENT_PATTERN.sub(" ", dedented)
    return any(pattern.search(stripped) for pattern in NON_TS_LANGUAGE_PATTERNS)


def extract_tags(snippet: str, language: str = "python") -> Tiers:
    """Los candidatos de un snippet (Python o TypeScript), separados por nivel.

    Prefiere el AST y cae al regex cuando el snippet no parsea.
    """
    normalized = language.strip().lower()
    if normalized == "typescript":
        return _extract_typescript_tags(snippet)
    try:
        tree = ast.parse(textwrap.dedent(snippet))
    except (SyntaxError, ValueError):
        return _extract_tags_regex(snippet)
    return _AstTagExtractor().extract(tree, _comment_words(snippet))


class _AstTagExtractor(ast.NodeVisitor):
    """Los mismos tres niveles, pero sobre el AST parseado."""

    def __init__(self) -> None:
        self.imports: list[str] = []
        self.calls: list[str] = []
        self.definitions: list[str] = []
        self.docstrings: list[str] = []
        self.has_lambda = False

    def extract(self, tree: ast.Module, comment_words: Iterable[str] = ()) -> Tiers:
        module_docstring = ast.get_docstring(tree)
        if module_docstring:
            self.docstrings.append(module_docstring)
        self.visit(tree)

        # Un nombre declarado en el snippet es estructura, no API, aunque se lo invoque
        apis = _keep_distinctive([*self.imports, *self.calls], exclude=set(self.definitions))
        # 'lambda' es keyword y la stop-list lo saca, pero como construccion dice algo
        lambdas = ("lambda",) if self.has_lambda else ()
        structures = (*_keep_distinctive(self.definitions), *lambdas)

        words: list[str] = []
        for doc in self.docstrings:
            found = DOMAIN_WORD_PATTERN.findall(doc)
            words.extend(word.lower() for word in found[:DOMAIN_WORDS_PER_DOCSTRING])
        words.extend(comment_words)
        domain = _keep_distinctive(words, exclude={*apis, *structures})

        imports = tuple(name for name in apis if name in self.imports)
        return Tiers(apis=apis, structures=structures, domain=domain, imports=imports)

    # Importaciones: el modulo raiz, igual que el regex
    def visit_Import(self, node: ast.Import) -> None:
        self.imports.extend(alias.name.split(".")[0] for alias in node.names)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        # Relativos ('from . import x') no nombran un modulo buscable
        if node.level == 0 and node.module:
            self.imports.append(node.module.split(".")[0])
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        # 'open(x).read()': el llamado de adentro aparece primero en el
        # fuente, asi que se lo visita antes de anotar este. Por lo
        # mismo, los argumentos se visitan a mano y no con generic_visit
        # (volveria a visitar el func)
        self.visit(node.func)
        callee = _callee_name(node.func)
        if callee:
            self.calls.append(callee)
        for argument in (*node.args, *node.keywords):
            self.visit(argument)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._definition(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._definition(node)
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._definition(node)
        self.generic_visit(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.has_lambda = True
        self.generic_visit(node)

    def _definition(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
    ) -> None:
        self.definitions.append(node.name)
        docstring = ast.get_docstring(node)
        if docstring:
            self.docstrings.append(docstring)


def _callee_name(func: ast.AST) -> str:
    """El nombre invocado: el ultimo componente de la cadena
    ('obj.method.items' -> 'items'), igual que veia el regex."""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _extract_tags_regex(snippet: str) -> Tiers:
    """Fallback de texto suelto: el snippet no parsea y aun asi puede tener tags."""
    definitions = DEFINITION_PATTERN.findall(snippet)
    imports = [from_module or module for from_module, module in IMPORT_PATTERN.findall(snippet)]
    calls = [
        match.group(2)
        for match in CALL_PATTERN.finditer(snippet)
        if match.group(1) is None
    ]

    # Un nombre declarado en el snippet es estructura, no API, aunque se lo invoque
    apis = _keep_distinctive([*imports, *calls], exclude=set(definitions))
    # 'lambda' es keyword y la stop-list lo saca, pero como construccion dice algo
    lambdas = ("lambda",) if LAMBDA_PATTERN.search(snippet) else ()
    structures = (*_keep_distinctive(definitions), *lambdas)

    words: list[str] = []
    for double, single in DOCSTRING_PATTERN.findall(snippet):
        found = DOMAIN_WORD_PATTERN.findall(double or single)
        words.extend(word.lower() for word in found[:DOMAIN_WORDS_PER_DOCSTRING])
    words.extend(_comment_words(snippet))
    domain = _keep_distinctive(words, exclude={*apis, *structures})

    return Tiers(
        apis=apis,
        structures=structures,
        domain=domain,
        imports=tuple(name for name in apis if name in imports),
        is_fallback=True,
    )


def _comment_words(snippet: str) -> list[str]:
    """Las palabras de dominio de los comentarios, con las primeras de cada uno.

    Con tokenize y no con un regex: un '#' adentro de un string no es un
    comentario. Con un snippet roto, quedan los comentarios leidos hasta el error.
    """
    words: list[str] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(textwrap.dedent(snippet)).readline):
            if token.type != tokenize.COMMENT or COMMENT_DIRECTIVE_PATTERN.match(token.string):
                continue
            found = [
                word
                for word in DOMAIN_WORD_PATTERN.findall(token.string)
                if word.lower() not in COMMENT_MARKERS
            ]
            words.extend(word.lower() for word in found[:DOMAIN_WORDS_PER_DOCSTRING])
    except (tokenize.TokenError, SyntaxError):
        pass
    return words


def _extract_typescript_tags(snippet: str) -> Tiers:
    dedented = textwrap.dedent(snippet)
    root = _parse_ts_root(dedented)
    if root.has_error:
        return _extract_typescript_tags_regex(snippet)

    imports: list[str] = []
    calls: list[str] = []
    definitions: list[str] = []
    comment_words: list[str] = []

    def visit(node) -> None:
        node_type = node.type
        if node_type == "comment":
            comment_words.extend(_ts_comment_words(_node_text(node)))
            return
        if node_type == "import_statement":
            module = _ts_source_module(node)
            if module:
                imports.append(module)
            return
        if node_type == "export_statement":
            module = _ts_source_module(node)
            if module:
                imports.append(module)
            for child in node.named_children:
                if child.type != "string":
                    visit(child)
            return
        if node_type in (
            "function_declaration",
            "generator_function_declaration",
            "class_declaration",
            "abstract_class_declaration",
            "method_definition",
            "interface_declaration",
            "type_alias_declaration",
            "enum_declaration",
        ):
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                definitions.append(_node_text(name_node))
            for child in node.named_children:
                visit(child)
            return
        if node_type in ("variable_declarator", "public_field_definition"):
            name_node = node.child_by_field_name("name")
            value_node = node.child_by_field_name("value")
            if (
                name_node is not None
                and value_node is not None
                and name_node.type in ("identifier", "property_identifier")
                and value_node.type
                in ("arrow_function", "function_expression", "generator_function")
            ):
                definitions.append(_node_text(name_node))
            for child in node.named_children:
                visit(child)
            return
        if node_type == "call_expression":
            func = node.child_by_field_name("function")
            args = node.child_by_field_name("arguments")
            if func is not None and func.type == "identifier" and _node_text(func) == "require":
                module = _ts_require_module(args)
                if module:
                    imports.append(module)
                return
            if func is not None:
                visit(func)
                callee = _ts_callee_name(func)
                if callee:
                    calls.append(callee)
            if args is not None:
                visit(args)
            return
        if node_type == "new_expression":
            ctor = node.child_by_field_name("constructor")
            if ctor is not None:
                visit(ctor)
                callee = _ts_callee_name(ctor)
                if callee:
                    calls.append(callee)
            args = node.child_by_field_name("arguments")
            if args is not None:
                visit(args)
            return
        for child in node.named_children:
            visit(child)

    visit(root)

    # No se emite la palabra literal 'arrow' en structures: en TS el codigo usa '=>'
    apis = _keep_distinctive(
        [*imports, *calls],
        exclude=set(definitions),
        ignored=TS_IGNORED_IDENTIFIERS,
    )
    structures = _keep_distinctive(definitions, ignored=TS_IGNORED_IDENTIFIERS)
    domain = _keep_distinctive(
        comment_words,
        exclude={*apis, *structures},
        ignored=TS_IGNORED_IDENTIFIERS,
    )
    return Tiers(
        apis=apis,
        structures=structures,
        domain=domain,
        imports=tuple(name for name in apis if name in imports),
    )


def _extract_typescript_tags_regex(snippet: str) -> Tiers:
    """Fallback de texto suelto para snippets TS/TSX que no parsean."""
    comments = TS_COMMENT_PATTERN.findall(snippet)
    # Quitamos strings y comentarios para no leer llamadas o imports falsos adentro de texto
    code_only = TS_STRING_OR_COMMENT_PATTERN.sub(" ", snippet)

    imports = [
        module
        for first, second in TS_IMPORT_PATTERN.findall(snippet)
        if (module := _normalize_ts_module(first or second))
    ]
    definitions = [
        first or second
        for first, second in TS_DEFINITION_PATTERN.findall(code_only)
        if first or second
    ]
    new_calls = TS_NEW_PATTERN.findall(code_only)
    calls = [
        match.group(2)
        for match in TS_CALL_PATTERN.finditer(code_only)
        if match.group(1) is None and match.group(2) != "require"
    ]
    # Preserva el orden aproximado de aparicion entre imports, llamadas y new
    raw_apis = [*imports, *calls, *new_calls]
    apis = _keep_distinctive(
        raw_apis,
        exclude=set(definitions),
        ignored=TS_IGNORED_IDENTIFIERS,
    )
    structures = _keep_distinctive(definitions, ignored=TS_IGNORED_IDENTIFIERS)
    comment_words: list[str] = []
    for comment in comments:
        comment_words.extend(_ts_comment_words(comment))
    domain = _keep_distinctive(
        comment_words,
        exclude={*apis, *structures},
        ignored=TS_IGNORED_IDENTIFIERS,
    )
    return Tiers(
        apis=apis,
        structures=structures,
        domain=domain,
        imports=tuple(name for name in apis if name in imports),
        is_fallback=True,
    )


def _ts_source_module(node) -> str:
    source = node.child_by_field_name("source")
    if source is None:
        return ""
    return _normalize_ts_module(_node_text(source))


def _ts_require_module(args) -> str:
    if args is None or args.named_child_count != 1:
        return ""
    arg = args.named_children[0]
    if arg.type != "string":
        return ""
    return _normalize_ts_module(_node_text(arg))


def _normalize_ts_module(raw: str) -> str:
    cleaned = raw.strip().strip("'\"`")
    if not cleaned or cleaned in (".", "..") or cleaned.startswith(("./", "../", "/")):
        return ""
    if cleaned.startswith("node:"):
        cleaned = cleaned[len("node:") :]
    if cleaned.startswith("@"):
        parts = cleaned.split("/")
        return "/".join(parts[:2]) if len(parts) >= 2 else cleaned
    return cleaned.split("/")[0]


def _ts_callee_name(node) -> str:
    if node.type in ("identifier", "property_identifier", "type_identifier"):
        return _node_text(node)
    if node.type == "member_expression":
        prop = node.child_by_field_name("property")
        if prop is not None and prop.type in ("property_identifier", "identifier"):
            return _node_text(prop)
    if node.type == "generic_type":
        name = node.child_by_field_name("name")
        if name is not None:
            return _node_text(name)
    return ""


def _ts_comment_words(raw: str) -> list[str]:
    if TS_COMMENT_DIRECTIVE_PATTERN.match(raw):
        return []
    cleaned = TS_JSDOC_TAG_PATTERN.sub(" ", raw)
    found = [
        word
        for word in DOMAIN_WORD_PATTERN.findall(cleaned)
        if word.lower() not in COMMENT_MARKERS
    ]
    return [word.lower() for word in found[:DOMAIN_WORDS_PER_DOCSTRING]]


def _node_text(node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def _keep_distinctive(
    names: Iterable[str],
    exclude: Container[str] = (),
    ignored: Container[str] = IGNORED_IDENTIFIERS,
) -> tuple[str, ...]:
    """Sin repetidos ni genericos, conservando el orden de aparicion."""
    kept = (
        name
        for name in names
        if _is_distinctive(name, ignored=ignored) and name not in exclude
    )
    return tuple(dict.fromkeys(kept))


def _is_distinctive(name: str, ignored: Container[str] = IGNORED_IDENTIFIERS) -> bool:
    is_dunder = name.startswith("__") and name.endswith("__")
    return (
        len(name) >= MIN_TAG_LENGTH
        and not is_dunder
        and name not in ignored
    )
