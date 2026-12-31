"""Etapa de resultados (#8): de los archivos y los scores a la lista que ve el
usuario.

Dos funciones puras. `merge_files` junta lo que devolvieron las queries de
search/code, un archivo por contenido (sha), sin repos privados. `to_results`
ordena los candidatos con score, los numera y los corta.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import parse_qs, unquote, urlparse

from .ast_subtrees import Subtree

# Cuantos resultados ve el usuario si no pide otra cantidad
DEFAULT_MAX_RESULTS: Final = 10

REPO_NAME_PATTERN: Final = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
BLOB_PATH_PATTERN: Final = re.compile(r"^/([^/]+/[^/]+)/blob/(.+)$")


@dataclass(frozen=True)
class Location:
    """Un repo publico donde esta el contenido."""

    repo: str
    path: str
    html_url: str | None


@dataclass(frozen=True)
class MergedFile:
    """Un contenido (sha) encontrado por una o mas queries."""

    sha: str
    # La copia publica que se baja
    item: dict[str, Any]
    # Los tipos de query que lo encontraron
    queries: tuple[str, ...]
    # Todos los repos publicos donde aparece
    locations: tuple[Location, ...]
    ref: str | None = None
    code: str | None = None


@dataclass(frozen=True)
class Candidate:
    """Un subarbol que llego a los embeddings, con el archivo del que salio."""

    file: MergedFile
    subtree: Subtree
    # Coseno del ranker semantico contra el snippet
    score: float


@dataclass(frozen=True)
class ResultQuery:
    kind: str
    q: str


@dataclass(frozen=True)
class Result:
    """Lo que ve el usuario: un subarbol, donde esta y que tan parecido es."""

    rank: int
    score: float
    sha: str
    locations: tuple[Location, ...]
    queries: tuple[ResultQuery, ...]
    name: str
    # El tipo de subarbol: function_definition o class_definition
    node: str
    parent: str | None
    start_line: int
    end_line: int
    code: str


def merge_files(
    bodies: Sequence[tuple[str, Any]], limit: int
) -> tuple[list[MergedFile], int]:
    """(tipo de query, resultados de GitHub) -> archivos por sha, y cuantos
    contenidos se descartaron por estar solo en repos privados.

    Acepta respuestas REST/MCP (`{"items": [...]}`), listas de `gh search code
    --json` (`[...]`) o diccionarios planos con `repo`, `path`, `ref` o `code`.
    Van primero los que encontraron mas queries (#19); a igualdad, el mejor
    puesto que les dio GitHub. Se corta en `limit`, el techo de archivos que
    se bajan.
    """
    items: dict[str, dict[str, Any]] = {}
    kinds: dict[str, list[str]] = {}
    best: dict[str, int] = {}
    locations: dict[str, list[Location]] = {}
    refs: dict[str, str] = {}
    codes: dict[str, str] = {}
    private: set[str] = set()
    for kind, body in bodies:
        for position, item in enumerate(_items_of(body)):
            if not isinstance(item, Mapping):
                continue
            repo = repo_of(item)
            path = _path_of(item, repo)
            sha = _sha_of(item)
            if not sha and (not repo or not path):
                continue
            key = sha or f"{repo}/{path}"
            # La query encontro este contenido aunque sea en una copia privada:
            # cuenta para el orden, sin nombrar el repo
            best[key] = min(best.get(key, position), position)
            found = kinds.setdefault(key, [])
            for query_kind in _item_queries(kind, item):
                if query_kind not in found:
                    found.append(query_kind)
            # Un solo token para todos: el codigo privado no sale de aca (#1)
            if _is_private(item):
                private.add(key)
                continue
            if not repo or not path:
                continue
            items.setdefault(key, dict(item))
            _add_location(
                locations.setdefault(key, []),
                Location(repo, path, _html_url_of(item)),
            )
            if key not in refs and (found_ref := extract_ref(item, repo=repo, path=path)):
                refs[key] = found_ref
            if key not in codes and isinstance(item.get("code"), str):
                codes[key] = item["code"]

    order = sorted(items, key=lambda key: (-len(kinds[key]), best[key]))[:limit]
    files = [
        MergedFile(
            key,
            items[key],
            tuple(kinds[key]),
            tuple(locations[key]),
            ref=refs.get(key),
            code=codes.get(key),
        )
        for key in order
    ]
    # Solo cuenta lo que no tiene copia publica: lo demas si se usa
    return files, len(private - items.keys())


def to_results(
    candidates: Sequence[Candidate], query_text: Mapping[str, str], max_results: int
) -> tuple[Result, ...]:
    """Candidatos con score -> resultados ordenados y numerados.

    Por score de mayor a menor. A igualdad, por repo, path y linea, para que dos
    corridas iguales den siempre el mismo orden.
    """
    ordered = sorted(candidates, key=_order)[:max_results]
    return tuple(_result(rank, c, query_text) for rank, c in enumerate(ordered, start=1))


def _order(candidate: Candidate) -> tuple[float, str, str, int]:
    # La menor ubicacion y no la primera: el orden de GitHub no tiene que decidir
    first = min(candidate.file.locations, key=lambda loc: (loc.repo, loc.path))
    return (-candidate.score, first.repo, first.path, candidate.subtree.start_line)


def _result(rank: int, candidate: Candidate, query_text: Mapping[str, str]) -> Result:
    subtree = candidate.subtree
    return Result(
        rank=rank,
        score=candidate.score,
        sha=candidate.file.sha,
        locations=candidate.file.locations,
        queries=tuple(ResultQuery(kind, query_text.get(kind, "")) for kind in candidate.file.queries),
        name=subtree.name,
        node=subtree.kind,
        parent=subtree.parent,
        start_line=subtree.start_line,
        end_line=subtree.end_line,
        code=subtree.code,
    )


def without_private(body: Any) -> Any:
    """Un resultado de GitHub (REST o `gh search code --json`) sin items privados."""
    if isinstance(body, dict) and isinstance(body.get("items"), list):
        return {
            **body,
            "items": [
                i for i in body["items"] if not (isinstance(i, Mapping) and _is_private(i))
            ],
        }
    if isinstance(body, list):
        return [i for i in body if not (isinstance(i, Mapping) and _is_private(i))]
    return body


def extract_ref(item: Mapping[str, Any], *, repo: str = "", path: str = "") -> str | None:
    """Saca el commit o branch (`ref`) de un hit REST, de `gh search code`, o plano."""
    if isinstance(explicit := item.get("ref"), str) and explicit.strip():
        ref = explicit.strip()
        return ref if ".." not in ref.split("/") else None

    if isinstance(url := item.get("url"), str) and url.strip():
        q_ref = parse_qs(urlparse(url).query).get("ref", [None])[0]
        if isinstance(q_ref, str) and q_ref.strip() and ".." not in q_ref.strip().split("/"):
            return q_ref.strip()

    for candidate_url in (item.get("html_url"), item.get("url")):
        if not isinstance(candidate_url, str) or not _is_blob_url(candidate_url):
            continue
        match = BLOB_PATH_PATTERN.match(unquote(urlparse(candidate_url.strip()).path))
        if not match:
            continue
        blob_repo, rest = match.group(1), match.group(2)
        if repo and blob_repo.lower() != repo.lower():
            continue
        clean_path = (path or _path_of(item, blob_repo)).lstrip("/")
        if clean_path and rest.endswith(f"/{clean_path}"):
            ref = rest[: -len(f"/{clean_path}")].strip("/")
        else:
            first_seg, sep, _ = rest.partition("/")
            ref = first_seg.strip() if sep else ""
        if ref and ".." not in ref.split("/"):
            return ref

    return None


def repo_of(item: Mapping[str, Any]) -> str:
    """Extrae `'owner/name'` de un hit REST, `gh search code`, MCP o plano."""
    candidate = _raw_repo_candidate(item)
    if not candidate:
        return ""
    clean = candidate.strip()
    if REPO_NAME_PATTERN.match(clean) and ".." not in clean.split("/"):
        return clean
    return ""


def _items_of(body: Any) -> Sequence[Any]:
    if isinstance(body, Mapping):
        raw = body.get("items")
        return raw if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) else ()
    if isinstance(body, Sequence) and not isinstance(body, (str, bytes)):
        return body
    return ()


def _sha_of(item: Mapping[str, Any]) -> str:
    raw = item.get("sha")
    return raw.strip() if isinstance(raw, str) and raw.strip() else ""


def _path_of(item: Mapping[str, Any], repo: str = "") -> str:
    raw = item.get("path")
    if not isinstance(raw, str):
        return ""
    clean = raw.strip().lstrip("/")
    if not clean or ".." in clean.split("/"):
        return ""
    return clean


def _item_queries(kind: str, item: Mapping[str, Any]) -> list[str]:
    collected: list[str] = []
    if kind:
        collected.append(kind)
    if isinstance(single := item.get("query"), str) and single.strip():
        collected.append(single.strip())
    if isinstance(many := item.get("queries"), Sequence) and not isinstance(many, (str, bytes)):
        for entry in many:
            if isinstance(entry, str) and entry.strip():
                collected.append(entry.strip())
    return list(dict.fromkeys(collected))


def _add_location(seen: list[Location], location: Location) -> None:
    for index, existing in enumerate(seen):
        if existing.repo == location.repo and existing.path == location.path:
            if existing.html_url is None and location.html_url is not None:
                seen[index] = location
            return
    seen.append(location)


def _html_url_of(item: Mapping[str, Any]) -> str | None:
    if isinstance(raw := item.get("html_url"), str) and raw.strip():
        return raw.strip()
    if isinstance(url := item.get("url"), str) and _is_blob_url(url):
        return url.strip()
    return None


def _is_blob_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    return (
        parsed.scheme in {"http", "https"}
        and parsed.hostname != "api.github.com"
        and bool(BLOB_PATH_PATTERN.match(unquote(parsed.path)))
    )


def _raw_repo_candidate(item: Mapping[str, Any]) -> str:
    if isinstance(direct := item.get("repo"), str) and direct.strip():
        return direct
    repo_val = item.get("repository")
    if isinstance(repo_val, str) and repo_val.strip():
        return repo_val
    if isinstance(repo_val, Mapping):
        for key in ("full_name", "nameWithOwner", "fullName"):
            if isinstance(val := repo_val.get(key), str) and val.strip():
                return val
        if isinstance(name := repo_val.get("name"), str) and name.strip():
            owner = repo_val.get("owner")
            if isinstance(owner, str) and owner.strip():
                return f"{owner.strip()}/{name.strip()}"
            if isinstance(owner, Mapping) and isinstance(login := owner.get("login"), str) and login.strip():
                return f"{login.strip()}/{name.strip()}"
    for candidate_url in (item.get("html_url"), item.get("url")):
        if isinstance(candidate_url, str) and _is_blob_url(candidate_url):
            match = BLOB_PATH_PATTERN.match(unquote(urlparse(candidate_url.strip()).path))
            if match:
                return match.group(1)
    return ""


def _mapping_is_private(obj: Mapping[str, Any]) -> bool:
    return bool(
        obj.get("private")
        or obj.get("isPrivate")
        or obj.get("is_private")
        or str(obj.get("visibility", "")).strip().lower() in {"private", "internal"}
    )


def _is_private(item: Mapping[str, Any]) -> bool:
    if _mapping_is_private(item):
        return True
    repo = item.get("repository")
    return isinstance(repo, Mapping) and _mapping_is_private(repo)
