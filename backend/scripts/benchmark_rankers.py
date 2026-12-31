"""Benchmark comparativo de rankers semanticos y barrido de MAX_TOKENS (#63).

Corre cada configuracion en un subproceso aislado para que `ru_maxrss` (Peak RSS)
y el tiempo de carga en frio no se contaminen entre modelos.

- `coderank-sym` / `coderank-asym`: corren en el venv actual (`transformers>=5.0.0`,
  `NomicBertModel` nativo con `trust_remote_code=False`).
- `codesage-small-v2`: corre en un entorno efimero `uv run --no-project` con
  `transformers>=4.45,<5`, porque `modeling_codesage.py` usa `Conv1D` y
  `get_head_mask` (removidos en `transformers 5.x`).

Uso (desde `backend/`):
    uv run python scripts/benchmark_rankers.py
    uv run python scripts/benchmark_rankers.py --json-out /tmp/benchmark_rankers_results.json
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
import re
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# =============================================================================
# MODO WORKER (solo stdlib + torch + transformers + psutil; sin snippet_search)
# =============================================================================


def _peak_rss_mib() -> float:
    ru_maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return ru_maxrss / (1024 * 1024)
    return ru_maxrss / 1024


def _average_ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg_rank
        i = j + 1
    return ranks


def _spearman_rho(xs: list[float], ys: list[float]) -> float:
    rx = _average_ranks(xs)
    ry = _average_ranks(ys)
    mx = sum(rx) / len(rx)
    my = sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    dy = math.sqrt(sum((b - my) ** 2 for b in ry))
    return num / (dx * dy) if dx > 0 and dy > 0 else 0.0


def _pairwise_inversions(scores_in_level_order: list[float]) -> int:
    inversions = 0
    n = len(scores_in_level_order)
    for i in range(n):
        for j in range(i + 1, n):
            if scores_in_level_order[j] > scores_in_level_order[i]:
                inversions += 1
    return inversions


def _roc_auc(pos_scores: list[float], neg_scores: list[float]) -> float:
    wins = 0.0
    total = len(pos_scores) * len(neg_scores)
    if total == 0:
        return 0.0
    for p in pos_scores:
        for n in neg_scores:
            if p > n:
                wins += 1.0
            elif p == n:
                wins += 0.5
    return wins / total


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)


def _run_worker(args: argparse.Namespace) -> int:
    import psutil
    import torch
    import transformers
    from transformers import AutoModel, AutoTokenizer

    workload = json.loads(Path(args.workload).read_text(encoding="utf-8"))
    max_tokens_list = [int(x) for x in args.max_tokens.split(",") if x.strip()]
    process = psutil.Process(os.getpid())

    rss_before_model = process.memory_info().rss / (1024 * 1024)
    load_start = time.perf_counter()
    tok_kwargs: dict[str, Any] = {"trust_remote_code": args.trust_remote_code}
    if args.add_eos:
        tok_kwargs["add_eos_token"] = True
    # modeling_codesage.py importa Conv1D desde transformers.modeling_utils (movido a pytorch_utils)
    if args.trust_remote_code and "codesage" in args.model.lower():
        from transformers import modeling_utils, pytorch_utils

        if not hasattr(modeling_utils, "Conv1D") and hasattr(pytorch_utils, "Conv1D"):
            modeling_utils.Conv1D = pytorch_utils.Conv1D
    tokenizer = AutoTokenizer.from_pretrained(args.model, **tok_kwargs)
    model = AutoModel.from_pretrained(args.model, trust_remote_code=args.trust_remote_code)
    model.to(torch.device("cpu"))
    model.eval()
    cold_start_s = time.perf_counter() - load_start
    rss_after_model = process.memory_info().rss / (1024 * 1024)

    def embed_one(text: str, *, cap: int, is_query: bool) -> tuple[torch.Tensor, bool]:
        prepared = f"{args.query_prefix}{text}" if is_query and args.query_prefix else text
        encoded = tokenizer(
            prepared,
            padding=False,
            truncation=True,
            max_length=cap,
            return_tensors="pt",
        )
        input_ids = encoded["input_ids"]
        attention_mask = encoded.get("attention_mask")
        if attention_mask is None:
            attention_mask = torch.ones_like(input_ids)
        truncated = bool(input_ids.shape[1] >= cap)
        with torch.no_grad():
            outputs = model(**encoded)
            hidden = outputs.last_hidden_state if hasattr(outputs, "last_hidden_state") else outputs[0]
            if args.pooling == "cls":
                pooled = hidden[:, 0]
            else:
                mask = attention_mask.unsqueeze(-1).to(hidden.dtype)
                pooled = (hidden * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1e-9)
            normed = torch.nn.functional.normalize(pooled, p=2, dim=1)
        return normed, truncated

    def score_pair(q_text: str, c_text: str, cap: int) -> tuple[float, float]:
        t0 = time.perf_counter()
        q_vec, _ = embed_one(q_text, cap=cap, is_query=True)
        c_vec, _ = embed_one(c_text, cap=cap, is_query=False)
        elapsed = time.perf_counter() - t0
        return float(torch.mm(q_vec, c_vec.T).item()), elapsed

    # Suite A: escalera monotonica (1024 tokens)
    suite_a: dict[str, Any] = {}
    for lang, ladder in workload["suite_a"].items():
        q_vec, _ = embed_one(ladder["original"], cap=1024, is_query=True)
        rows = []
        scores_ordered: list[float] = []
        for item in ladder["levels"]:
            c_vec, _ = embed_one(item["code"], cap=1024, is_query=False)
            score = float(torch.mm(q_vec, c_vec.T).item())
            scores_ordered.append(score)
            rows.append({"level": item["level"], "label": item["label"], "score": score})
        expected = [float(r["level"]) for r in rows]
        desc_vals = [-s for s in scores_ordered]
        clones = [r["score"] for r in rows if 1 <= r["level"] <= 3]
        hard_neg = [r["score"] for r in rows if 4 <= r["level"] <= 7]
        unrelated = [r["score"] for r in rows if 8 <= r["level"] <= 11]
        mean_clones = sum(clones) / len(clones)
        mean_hard = sum(hard_neg) / len(hard_neg)
        mean_unrel = sum(unrelated) / len(unrelated)
        suite_a[lang] = {
            "rows": rows,
            "spearman_rho": _spearman_rho(expected, desc_vals),
            "inversions": _pairwise_inversions(scores_ordered),
            "total_pairs": len(rows) * (len(rows) - 1) // 2,
            "mean_clones": mean_clones,
            "mean_hard_neg": mean_hard,
            "mean_unrelated": mean_unrel,
            "margin_clones_vs_hard": mean_clones - mean_hard,
            "margin_clones_vs_unrel": mean_clones - mean_unrel,
        }

    # Suite B: pares funcionales vs negativos dificiles y faciles (1024 tokens)
    suite_b: dict[str, Any] = {}
    for lang, pairs in workload["suite_b"].items():
        pair_results = []
        pos_scores: list[float] = []
        hard_scores: list[float] = []
        all_neg_scores: list[float] = []
        for pair in pairs:
            score, _ = score_pair(pair["a"], pair["b"], 1024)
            pair_results.append(
                {"name": pair["name"], "kind": pair["kind"], "score": score}
            )
            if pair["kind"] == "pos":
                pos_scores.append(score)
            else:
                all_neg_scores.append(score)
                if pair["kind"] == "hard_neg":
                    hard_scores.append(score)
        mean_pos = sum(pos_scores) / len(pos_scores)
        mean_hard = sum(hard_scores) / len(hard_scores)
        mean_neg = sum(all_neg_scores) / len(all_neg_scores)
        suite_b[lang] = {
            "pairs": pair_results,
            "mean_pos": mean_pos,
            "mean_hard_neg": mean_hard,
            "mean_neg_all": mean_neg,
            "margin_pos_vs_neg": mean_pos - mean_neg,
            "margin_pos_vs_hard": mean_pos - mean_hard,
            "gap_min_pos_max_neg": min(pos_scores) - max(all_neg_scores),
            "roc_auc": _roc_auc(pos_scores, all_neg_scores),
        }

    # Suite C1 & C2: latencia CPU, truncamiento y RSS para K=50 candidatos por cap
    def sweep_candidates(query: str, candidates: list[str]) -> list[dict[str, Any]]:
        results = []
        for cap in max_tokens_list:
            truncated_count = 0
            start = time.perf_counter()
            q_vec, q_trunc = embed_one(query, cap=cap, is_query=True)
            if q_trunc:
                truncated_count += 1
            for cand in candidates:
                c_vec, c_trunc = embed_one(cand, cap=cap, is_query=False)
                _ = float(torch.mm(q_vec, c_vec.T).item())
                if c_trunc:
                    truncated_count += 1
            elapsed = time.perf_counter() - start
            rss_after = process.memory_info().rss / (1024 * 1024)
            results.append(
                {
                    "max_tokens": cap,
                    "candidates": len(candidates),
                    "wall_s": elapsed,
                    "ms_per_candidate": (elapsed / len(candidates)) * 1000.0,
                    "truncated_candidates": truncated_count - (1 if q_trunc else 0),
                    "truncated_pct": (
                        (truncated_count - (1 if q_trunc else 0)) / len(candidates)
                    )
                    * 100.0,
                    "query_truncated": q_trunc,
                    "rss_after_mib": rss_after,
                    "peak_rss_mib": _peak_rss_mib(),
                }
            )
        return results

    suite_c1 = sweep_candidates(workload["suite_c1"]["query"], workload["suite_c1"]["candidates"])
    suite_c2 = sweep_candidates(workload["suite_c2"]["query"], workload["suite_c2"]["candidates"])

    # Suite C3: impacto de truncamiento en pares largos (Py y TS)
    suite_c3: dict[str, Any] = {}
    for lang, pair in workload["suite_c3"].items():
        tok_a = len(tokenizer.encode(pair["a"], add_special_tokens=False))
        tok_b = len(tokenizer.encode(pair["b"], add_special_tokens=False))
        sweep = []
        for cap in max_tokens_list:
            score, elapsed = score_pair(pair["a"], pair["b"], cap)
            sweep.append(
                {
                    "max_tokens": cap,
                    "score": score,
                    "wall_s": elapsed,
                    "truncated": tok_a >= cap or tok_b >= cap,
                }
            )
        suite_c3[lang] = {
            "name": pair["name"],
            "raw_tokens_a": tok_a,
            "raw_tokens_b": tok_b,
            "sweep": sweep,
        }

    # Suite C4: distribucion de tokens por linea no vacia en subarboles reales
    suite_c4: dict[str, Any] = {}
    for lang, items in workload["suite_c4"].items():
        tpl_values: list[float] = []
        raw_tokens_list: list[int] = []
        for item in items:
            raw_toks = len(tokenizer.encode(item["code"], add_special_tokens=False))
            lines = item["lines"]
            if lines > 0:
                tpl_values.append(raw_toks / lines)
                raw_tokens_list.append(raw_toks)
        p50 = _percentile(tpl_values, 50)
        p75 = _percentile(tpl_values, 75)
        p90 = _percentile(tpl_values, 90)
        p99 = _percentile(tpl_values, 99)
        tmax = max(tpl_values) if tpl_values else 0.0
        projections = []
        for snippet_lines in (5, 15, 40, 80, 120):
            max_lines = snippet_lines * 4.0
            projections.append(
                {
                    "snippet_lines": snippet_lines,
                    "max_subtree_lines_4x": int(max_lines),
                    "est_tokens_p50": max_lines * p50,
                    "est_tokens_p90": max_lines * p90,
                }
            )
        suite_c4[lang] = {
            "sample_count": len(tpl_values),
            "tokens_per_line": {
                "p50": p50,
                "p75": p75,
                "p90": p90,
                "p99": p99,
                "max": tmax,
            },
            "implied_line_cap_p90": {
                str(cap): (cap / p90) if p90 > 0 else 0.0 for cap in (512, 1024, 2048)
            },
            "projections_4x": projections,
        }

    report = {
        "label": args.label,
        "model": args.model,
        "pooling": args.pooling,
        "query_prefix": args.query_prefix,
        "add_eos": args.add_eos,
        "trust_remote_code": args.trust_remote_code,
        "transformers_version": transformers.__version__,
        "torch_version": torch.__version__,
        "cold_start_s": cold_start_s,
        "rss_before_model_mib": rss_before_model,
        "rss_after_model_mib": rss_after_model,
        "peak_rss_mib": _peak_rss_mib(),
        "suite_a": suite_a,
        "suite_b": suite_b,
        "suite_c1_python_50": suite_c1,
        "suite_c2_ts_50": suite_c2,
        "suite_c3_long_pairs": suite_c3,
        "suite_c4_stage4_coupling": suite_c4,
    }
    Path(args.out).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


# =============================================================================
# MODO ORQUESTADOR (usa backend/.venv con snippet_search + tree-sitter)
# =============================================================================

BACKEND_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_ROOT.parent
FIXTURES_DIR = BACKEND_ROOT / "tests" / "fixtures"
SCRIPTS_DIR = BACKEND_ROOT / "scripts"
FRONTEND_SRC = REPO_ROOT / "frontend" / "src"
UV_BIN = "/Users/theonobile/.local/bin/uv"
QUERY_PREFIX_NOMIC = "Represent this query for searching relevant code: "


def _parse_ladder(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    blocks: list[tuple[str, str]] = []
    header: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        if line.startswith("#@@ "):
            if header is not None:
                blocks.append((header, "\n".join(buf).strip()))
            header = line[4:].strip()
            buf = []
        else:
            buf.append(line)
    if header is not None:
        blocks.append((header, "\n".join(buf).strip()))

    original = ""
    levels = []
    for hdr, code in blocks:
        tag = hdr.split("|", 1)[0].strip()
        if tag == "ORIGINAL":
            original = code
        else:
            match = re.search(r"(\d+)", tag)
            if match:
                levels.append({"level": int(match.group(1)), "label": hdr, "code": code})
    levels.sort(key=lambda r: r["level"])
    return {"original": original, "levels": levels}


def _count_non_blank(code: str) -> int:
    return sum(1 for line in code.splitlines() if line.strip())


def _extract_python_subtrees(min_lines: int = 3) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for path in sorted(FIXTURES_DIR.glob("*.py.txt")):
        source = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                segment = ast.get_source_segment(source, node)
                if segment:
                    non_blank = _count_non_blank(segment)
                    if non_blank >= min_lines:
                        items.append({"name": node.name, "lines": non_blank, "code": segment})
    return items


def _extract_ts_subtrees(min_lines: int = 3) -> list[dict[str, Any]]:
    src = BACKEND_ROOT / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from snippet_search.ast_subtrees import _definitions_ts, _parse

    candidates: list[Path] = []
    candidates.extend(sorted(FRONTEND_SRC.rglob("*.ts")))
    candidates.extend(sorted(FRONTEND_SRC.rglob("*.tsx")))
    candidates.extend(sorted(FIXTURES_DIR.glob("*.ts.txt")))
    candidates.extend(sorted(FIXTURES_DIR.glob("*.tsx.txt")))

    items: list[dict[str, Any]] = []
    for path in candidates:
        if ".test." in path.name or path.name == "ts_broken.ts.txt":
            continue
        source = path.read_text(encoding="utf-8")
        fake_path = path.name[:-4] if path.name.endswith(".txt") else path.name
        root = _parse(source, "typescript", path=fake_path, allow_tsx_fallback=True)
        if root.has_error:
            continue
        lines = source.split("\n")
        for item in _definitions_ts(root):
            if item.is_class:
                continue
            start, end = item.extract_node.start_point.row, item.extract_node.end_point.row
            code = "\n".join(lines[start : end + 1])
            non_blank = _count_non_blank(code)
            if non_blank >= min_lines:
                items.append({"name": item.name, "lines": non_blank, "code": code})
    return items


def _extract_bisect_fn(name: str) -> str:
    source = (FIXTURES_DIR / "cpython_bisect.py.txt").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            seg = ast.get_source_segment(source, node)
            if seg:
                return seg
    raise RuntimeError(f"Function {name} not found in cpython_bisect.py.txt")


def _synthetic_long_ts_functions(count: int) -> list[str]:
    """Genera funciones TS medias/largas (80-180 lineas) para estresar K=50 y truncamiento."""
    generated: list[str] = []
    for idx in range(count):
        body_lines = 70 + (idx % 6) * 20  # 70..170 lineas utiles
        lines = [
            f"export function analyzeBatch{idx}(records: Array<{{ id: string; value: number; group: string }}>): Record<string, number> {{",
            "  const totals: Record<string, number> = {};",
            "  let grandTotal = 0;",
        ]
        for step in range(body_lines):
            lines.append(
                f"  const weight{step} = records.length > {step % 7} ? ({step % 11} + 1) : 1;"
            )
            if step % 5 == 0:
                lines.append(f"  grandTotal += weight{step};")
        lines.append("  for (const rec of records) {")
        lines.append("    totals[rec.group] = (totals[rec.group] ?? 0) + rec.value + grandTotal;")
        lines.append("  }")
        lines.append("  return totals;")
        lines.append("}")
        generated.append("\n".join(lines))
    return generated


def _build_workload() -> dict[str, Any]:
    word_freq_a = (SCRIPTS_DIR / "word_freq_A.py").read_text(encoding="utf-8")
    word_freq_b = (SCRIPTS_DIR / "word_freq_B.py").read_text(encoding="utf-8")
    insort_right = _extract_bisect_fn("insort_right")
    bisect_left_py = _extract_bisect_fn("bisect_left")

    insert_sorted_py = """\
def insert_sorted(items, value):
    for index, current in enumerate(items):
        if value < current:
            items.insert(index, value)
            return items
    items.append(value)
    return items
"""

    bfs_deque_py = """\
from collections import deque

def bfs_shortest_path(graph, start, goal):
    queue = deque([(start, [start])])
    visited = {start}
    while queue:
        node, path = queue.popleft()
        if node == goal:
            return path
        for neighbor in graph.get(node, ()):
            if neighbor not in visited:
                visited.add(neighbor)
                queue.append((neighbor, path + [neighbor]))
    return None
"""

    bfs_levels_py = """\
def shortest_hops(adjacency, origin, target):
    if origin == target:
        return [origin]
    frontier = [[origin]]
    seen = {origin}
    while frontier:
        next_frontier = []
        for route in frontier:
            last = route[-1]
            for nxt in adjacency.get(last, ()):
                if nxt == target:
                    return route + [nxt]
                if nxt not in seen:
                    seen.add(nxt)
                    next_frontier.append(route + [nxt])
        frontier = next_frontier
    return None
"""

    retry_loop_py = """\
import time

def retry_with_backoff(fn, attempts=3, base_delay=0.2):
    delay = base_delay
    last_error = None
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(delay)
                delay *= 2
    raise last_error
"""

    retry_deco_py = """\
import functools
import time

def exponential_retry(max_tries=3, initial_wait=0.2):
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            wait = initial_wait
            for idx in range(max_tries):
                try:
                    return func(*args, **kwargs)
                except Exception:
                    if idx == max_tries - 1:
                        raise
                    time.sleep(wait)
                    wait *= 2
        return wrapper
    return decorator
"""

    lru_ordered_py = """\
from collections import OrderedDict

class LRUCache:
    def __init__(self, capacity):
        self.capacity = capacity
        self.store = OrderedDict()

    def get(self, key):
        if key not in self.store:
            return None
        self.store.move_to_end(key)
        return self.store[key]

    def put(self, key, value):
        if key in self.store:
            self.store.move_to_end(key)
        self.store[key] = value
        if len(self.store) > self.capacity:
            self.store.popitem(last=False)
"""

    lru_dict_py = """\
class BoundedCache:
    def __init__(self, limit):
        self.limit = limit
        self._items = {}

    def get(self, key):
        if key not in self._items:
            return None
        val = self._items.pop(key)
        self._items[key] = val
        return val

    def put(self, key, value):
        if key in self._items:
            self._items.pop(key)
        elif len(self._items) >= self.limit:
            oldest = next(iter(self._items))
            self._items.pop(oldest)
        self._items[key] = value
"""

    dedupe_py = """\
def dedupe_preserve_order(items):
    seen = set()
    result = []
    for current in items:
        if current not in seen:
            seen.add(current)
            result.append(current)
    return result
"""

    token_bucket_py = """\
import time

class TokenBucket:
    def __init__(self, rate, capacity):
        self.rate = rate
        self.capacity = capacity
        self.tokens = capacity
        self.updated_at = time.monotonic()

    def acquire(self, amount=1):
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated_at) * self.rate)
        self.updated_at = now
        if self.tokens < amount:
            time.sleep((amount - self.tokens) / self.rate)
            self.tokens = 0
        else:
            self.tokens -= amount
"""

    topo_sort_py = """\
from collections import deque

def topological_sort_kahn(graph):
    indegree = {node: 0 for node in graph}
    for node, deps in graph.items():
        for dep in deps:
            indegree[dep] = indegree.get(dep, 0) + 1
    queue = deque([n for n, deg in indegree.items() if deg == 0])
    order = []
    while queue:
        node = queue.popleft()
        order.append(node)
        for dep in graph.get(node, ()):
            indegree[dep] -= 1
            if indegree[dep] == 0:
                queue.append(dep)
    return order
"""

    parse_csv_py = """\
def parse_csv_rows(text, delimiter=","):
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    headers = [h.strip() for h in lines[0].split(delimiter)]
    rows = []
    for line in lines[1:]:
        values = [v.strip() for v in line.split(delimiter)]
        rows.append(dict(zip(headers, values)))
    return rows
"""

    # TypeScript Suite B
    bisect_left_ts = """\
export function bisectLeft<T>(items: readonly T[], target: T): number {
  let low = 0;
  let high = items.length;
  while (low < high) {
    const mid = (low + high) >>> 1;
    if (items[mid] < target) low = mid + 1;
    else high = mid;
  }
  return low;
}
"""

    lower_bound_ts = """\
export const lowerBound = <T>(
  arr: readonly T[],
  value: T,
  left = 0,
  right = arr.length,
): number => {
  if (left >= right) return left;
  const center = Math.floor((left + right) / 2);
  return arr[center] < value
    ? lowerBound(arr, value, center + 1, right)
    : lowerBound(arr, value, left, center);
};
"""

    debounce_fn_ts = """\
export function debounce<T extends (...args: unknown[]) => void>(fn: T, delayMs: number) {
  let timer: ReturnType<typeof setTimeout> | null = null;
  return (...args: Parameters<T>) => {
    if (timer !== null) clearTimeout(timer);
    timer = setTimeout(() => {
      timer = null;
      fn(...args);
    }, delayMs);
  };
}
"""

    debouncer_cls_ts = """\
export class Debouncer<T extends (...args: unknown[]) => void> {
  private handle: ReturnType<typeof setTimeout> | undefined;
  constructor(private readonly callback: T, private readonly waitMs: number) {}

  schedule(...args: Parameters<T>): void {
    if (this.handle !== undefined) clearTimeout(this.handle);
    this.handle = setTimeout(() => {
      this.handle = undefined;
      this.callback(...args);
    }, this.waitMs);
  }
}
"""

    group_by_ts = """\
export function groupBy<T, K>(items: readonly T[], keyFn: (item: T) => K): Map<K, T[]> {
  const groups = new Map<K, T[]>();
  for (const item of items) {
    const key = keyFn(item);
    const bucket = groups.get(key);
    if (bucket) bucket.push(item);
    else groups.set(key, [item]);
  }
  return groups;
}
"""

    partition_key_ts = """\
export const partitionByKey = <T>(
  list: readonly T[],
  selector: (entry: T) => string,
): Record<string, T[]> =>
  list.reduce<Record<string, T[]>>((acc, entry) => {
    const k = selector(entry);
    (acc[k] ??= []).push(entry);
    return acc;
  }, {});
"""

    map_conc_ts = """\
export async function mapWithConcurrency<T, R>(
  items: readonly T[],
  limit: number,
  worker: (item: T, index: number) => Promise<R>,
): Promise<R[]> {
  const results = new Array<R>(items.length);
  let nextIndex = 0;
  async function run(): Promise<void> {
    while (nextIndex < items.length) {
      const current = nextIndex++;
      results[current] = await worker(items[current], current);
    }
  }
  const pool = Array.from({ length: Math.min(limit, items.length) }, () => run());
  await Promise.all(pool);
  return results;
}
"""

    bounded_queue_ts = """\
export async function runBoundedQueue<T, R>(
  tasks: readonly T[],
  maxParallel: number,
  handler: (task: T) => Promise<R>,
): Promise<R[]> {
  const out: R[] = new Array(tasks.length);
  const active = new Set<Promise<void>>();
  for (let i = 0; i < tasks.length; i++) {
    const p = handler(tasks[i]).then((res) => {
      out[i] = res;
      active.delete(p);
    });
    active.add(p);
    if (active.size >= maxParallel) await Promise.race(active);
  }
  await Promise.all(active);
  return out;
}
"""

    rank_list_tsx = (FIXTURES_DIR / "ts_component.tsx.txt").read_text(encoding="utf-8")
    filtered_items_tsx = """\
import { useMemo } from "react";

type Props = { entries: string[]; search: string };

export const FilteredItems = ({ entries, search }: Props) => {
  const visible = useMemo(() => {
    const term = search.trim().toLowerCase();
    return term ? entries.filter((e) => e.toLowerCase().includes(term)) : entries;
  }, [entries, search]);

  return (
    <ol className="filtered-items">
      {visible.map((entry) => (
        <li key={entry}>{entry}</li>
      ))}
    </ol>
  );
};
"""

    throttle_ts = """\
export function throttle<T extends (...args: unknown[]) => void>(fn: T, intervalMs: number) {
  let locked = false;
  return (...args: Parameters<T>) => {
    if (locked) return;
    fn(...args);
    locked = true;
    setTimeout(() => {
      locked = false;
    }, intervalMs);
  };
}
"""

    count_by_ts = """\
export function countBy<T>(items: readonly T[], keyFn: (item: T) => string): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const item of items) {
    const key = keyFn(item);
    counts[key] = (counts[key] ?? 0) + 1;
  }
  return counts;
}
"""

    partition_pivot_ts = """\
export function partitionPivot(nums: number[], low: number, high: number): number {
  const pivot = nums[high];
  let i = low;
  for (let j = low; j < high; j++) {
    if (nums[j] <= pivot) {
      [nums[i], nums[j]] = [nums[j], nums[i]];
      i++;
    }
  }
  [nums[i], nums[high]] = [nums[high], nums[i]];
  return i;
}
"""

    parse_qs_ts = """\
export function parseQueryString(query: string): Record<string, string> {
  const params: Record<string, string> = {};
  const trimmed = query.startsWith("?") ? query.slice(1) : query;
  for (const pair of trimmed.split("&")) {
    if (!pair) continue;
    const [k, v = ""] = pair.split("=");
    params[decodeURIComponent(k)] = decodeURIComponent(v);
  }
  return params;
}
"""

    deep_clone_ts = """\
export function deepClone<T>(value: T): T {
  if (value === null || typeof value !== "object") return value;
  if (Array.isArray(value)) return value.map((item) => deepClone(item)) as unknown as T;
  const copy: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
    copy[k] = deepClone(v);
  }
  return copy as T;
}
"""

    # Suite C3: par largo en TypeScript (~130 lineas, espejo de word_freq_A/B)
    ts_word_freq_a = """\
import { readFileSync } from "node:fs";

const STOPWORDS = new Set([
  "the", "a", "an", "and", "or", "of", "to", "in", "is", "it",
  "that", "for", "on", "with", "as", "at", "by", "be", "this", "from",
]);

export interface WordEntry {
  word: string;
  count: number;
  share: number;
}

export function loadUtf8Document(filePath: string): string {
  const content = readFileSync(filePath, { encoding: "utf-8" });
  if (!content.length) {
    return "";
  }
  return content;
}

export function extractAlphabeticTokens(rawText: string): string[] {
  const lowered = rawText.toLowerCase();
  const matches = lowered.match(/[a-z']+/g);
  if (!matches) {
    return [];
  }
  return matches.filter((token) => token.length > 1 && !STOPWORDS.has(token));
}

export function buildFrequencyMap(tokens: readonly string[]): Map<string, number> {
  const counts = new Map<string, number>();
  for (const token of tokens) {
    const previous = counts.get(token) ?? 0;
    counts.set(token, previous + 1);
  }
  return counts;
}

export function selectTopWords(
  counts: Map<string, number>,
  totalTokens: number,
  limit = 10,
): WordEntry[] {
  const entries = Array.from(counts.entries());
  entries.sort((left, right) => {
    if (right[1] !== left[1]) {
      return right[1] - left[1];
    }
    return left[0].localeCompare(right[0]);
  });
  return entries.slice(0, limit).map(([word, count]) => ({
    word,
    count,
    share: totalTokens > 0 ? (count * 100) / totalTokens : 0,
  }));
}

export function formatFrequencyTable(rows: readonly WordEntry[]): string {
  const header = `${"word".padEnd(16)}${"count".padStart(8)}${"share".padStart(10)}`;
  const divider = "-".repeat(header.length);
  const body = rows.map(
    (row) =>
      `${row.word.padEnd(16)}${String(row.count).padStart(8)}${row.share.toFixed(1).padStart(9)}%`,
  );
  return [header, divider, ...body].join("\\n");
}

export function summarizeWordFrequencies(filePath: string, topN = 10): string {
  const raw = loadUtf8Document(filePath);
  const tokens = extractAlphabeticTokens(raw);
  const map = buildFrequencyMap(tokens);
  const top = selectTopWords(map, tokens.length, topN);
  return formatFrequencyTable(top);
}
"""

    ts_word_freq_b = """\
import fs from "node:fs";

const IGNORED_TERMS = [
  "the", "a", "an", "and", "or", "of", "to", "in", "is", "it",
  "that", "for", "on", "with", "as", "at", "by", "be", "this", "from",
];

type FrequencyRow = {
  term: string;
  hits: number;
  percent: number;
};

function readSourceText(filename: string): string {
  return fs.readFileSync(filename, "utf-8");
}

function tokenizeManually(source: string): string[] {
  const normalized = source.toLowerCase();
  const output: string[] = [];
  let buffer = "";
  for (let i = 0; i < normalized.length; i++) {
    const ch = normalized[i];
    const isLetter = ch >= "a" && ch <= "z";
    if (isLetter || ch === "'") {
      buffer += ch;
    } else if (buffer.length > 0) {
      output.push(buffer);
      buffer = "";
    }
  }
  if (buffer.length > 0) {
    output.push(buffer);
  }
  return output;
}

function tallyTerms(words: string[]): { table: Record<string, number>; kept: number } {
  const table: Record<string, number> = {};
  let kept = 0;
  for (const word of words) {
    if (word.length < 2 || IGNORED_TERMS.includes(word)) {
      continue;
    }
    table[word] = (table[word] ?? 0) + 1;
    kept += 1;
  }
  return { table, kept };
}

function pickHighest(table: Record<string, number>, total: number, k: number): FrequencyRow[] {
  const remaining = Object.entries(table);
  const chosen: FrequencyRow[] = [];
  while (remaining.length > 0 && chosen.length < k) {
    let bestIdx = 0;
    for (let i = 1; i < remaining.length; i++) {
      const [term, hits] = remaining[i];
      const [bestTerm, bestHits] = remaining[bestIdx];
      if (hits > bestHits || (hits === bestHits && term < bestTerm)) {
        bestIdx = i;
      }
    }
    const [pickedTerm, pickedHits] = remaining.splice(bestIdx, 1)[0];
    chosen.push({
      term: pickedTerm,
      hits: pickedHits,
      percent: total > 0 ? (pickedHits * 100.0) / total : 0,
    });
  }
  return chosen;
}

export function renderTermHistogram(filename: string, limit = 10): string {
  const raw = readSourceText(filename);
  const tokens = tokenizeManually(raw);
  const { table, kept } = tallyTerms(tokens);
  const topRows = pickHighest(table, kept, limit);
  const lines = ["word".padEnd(16) + "count".padStart(8) + "share".padStart(10)];
  for (const row of topRows) {
    lines.push(
      row.term.padEnd(16) +
        String(row.hits).padStart(8) +
        `${row.percent.toFixed(1)}%`.padStart(10),
    );
  }
  return lines.join("\\n");
}
"""

    py_all = _extract_python_subtrees(min_lines=3)
    ts_all = _extract_ts_subtrees(min_lines=3)
    if len(py_all) < 50:
        raise RuntimeError(f"Expected >= 50 Python functions in fixtures, got {len(py_all)}")
    py_50 = [item["code"] for item in py_all[:50]]

    ts_codes = [item["code"] for item in ts_all]
    # Asegurar exactamente 50 funciones TS incluyendo funciones medias/largas reales o sinteticas
    if len(ts_codes) >= 44:
        ts_50 = ts_codes[:44] + _synthetic_long_ts_functions(6)
    else:
        ts_50 = ts_codes + _synthetic_long_ts_functions(50 - len(ts_codes))

    return {
        "suite_a": {
            "python": _parse_ladder(SCRIPTS_DIR / "testing_snippets.txt"),
            "typescript": _parse_ladder(SCRIPTS_DIR / "testing_snippets_ts.txt"),
        },
        "suite_b": {
            "python": [
                {"name": "word_freq_A vs B", "kind": "pos", "a": word_freq_a, "b": word_freq_b},
                {"name": "insert_sorted vs insort_right", "kind": "pos", "a": insert_sorted_py, "b": insort_right},
                {"name": "bfs_deque vs bfs_levels", "kind": "pos", "a": bfs_deque_py, "b": bfs_levels_py},
                {"name": "retry_loop vs retry_decorator", "kind": "pos", "a": retry_loop_py, "b": retry_deco_py},
                {"name": "LRUCache(OrderedDict) vs BoundedCache(dict)", "kind": "pos", "a": lru_ordered_py, "b": lru_dict_py},
                {"name": "insert_sorted vs dedupe_preserve_order", "kind": "hard_neg", "a": insert_sorted_py, "b": dedupe_py},
                {"name": "retry_loop vs TokenBucket", "kind": "hard_neg", "a": retry_loop_py, "b": token_bucket_py},
                {"name": "bfs_deque vs topological_sort_kahn", "kind": "hard_neg", "a": bfs_deque_py, "b": topo_sort_py},
                {"name": "word_freq_A vs bisect_left", "kind": "easy_neg", "a": word_freq_a, "b": bisect_left_py},
                {"name": "LRUCache vs parse_csv_rows", "kind": "easy_neg", "a": lru_ordered_py, "b": parse_csv_py},
            ],
            "typescript": [
                {"name": "bisectLeft vs lowerBound(arrow rec)", "kind": "pos", "a": bisect_left_ts, "b": lower_bound_ts},
                {"name": "debounce(closure) vs Debouncer(class)", "kind": "pos", "a": debounce_fn_ts, "b": debouncer_cls_ts},
                {"name": "groupBy(Map) vs partitionByKey(reduce)", "kind": "pos", "a": group_by_ts, "b": partition_key_ts},
                {"name": "mapWithConcurrency vs runBoundedQueue", "kind": "pos", "a": map_conc_ts, "b": bounded_queue_ts},
                {"name": "RankList.tsx vs FilteredItems.tsx", "kind": "pos", "a": rank_list_tsx, "b": filtered_items_tsx},
                {"name": "debounce vs throttle", "kind": "hard_neg", "a": debounce_fn_ts, "b": throttle_ts},
                {"name": "groupBy vs countBy", "kind": "hard_neg", "a": group_by_ts, "b": count_by_ts},
                {"name": "bisectLeft vs partitionPivot", "kind": "hard_neg", "a": bisect_left_ts, "b": partition_pivot_ts},
                {"name": "RankList.tsx vs parseQueryString", "kind": "easy_neg", "a": rank_list_tsx, "b": parse_qs_ts},
                {"name": "mapWithConcurrency vs deepClone", "kind": "easy_neg", "a": map_conc_ts, "b": deep_clone_ts},
            ],
        },
        "suite_c1": {"query": insert_sorted_py, "candidates": py_50},
        "suite_c2": {"query": bisect_left_ts, "candidates": ts_50},
        "suite_c3": {
            "python": {"name": "word_freq_A vs word_freq_B", "a": word_freq_a, "b": word_freq_b},
            "typescript": {"name": "ts_word_freq_A vs ts_word_freq_B", "a": ts_word_freq_a, "b": ts_word_freq_b},
        },
        "suite_c4": {
            "python": py_all,
            "typescript": ts_all,
        },
    }


def _print_markdown_summary(reports: list[dict[str, Any]]) -> None:
    print("\n# Resumen Benchmark Rankers (#63)\n")
    print("## Carga y RAM base")
    print("| Config | Transformers | Cold start (s) | RSS antes (MiB) | RSS tras carga (MiB) | Peak RSS (MiB) |")
    print("| --- | --- | ---: | ---: | ---: | ---: |")
    for r in reports:
        print(
            f"| {r['label']} | {r['transformers_version']} | {r['cold_start_s']:.2f} | "
            f"{r['rss_before_model_mib']:.1f} | {r['rss_after_model_mib']:.1f} | {r['peak_rss_mib']:.1f} |"
        )

    for lang in ("python", "typescript"):
        print(f"\n## Suite A — Escalera monotonica ({lang})")
        print("| Config | Spearman rho | Inversiones (/55) | Media N1-3 | Media N4-7 | Media N8-11 | Margen vs Hard | Margen vs Unrel |")
        print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for r in reports:
            a = r["suite_a"][lang]
            print(
                f"| {r['label']} | {a['spearman_rho']:.4f} | {a['inversions']} | "
                f"{a['mean_clones']:.4f} | {a['mean_hard_neg']:.4f} | {a['mean_unrelated']:.4f} | "
                f"{a['margin_clones_vs_hard']:.4f} | {a['margin_clones_vs_unrel']:.4f} |"
            )

    for lang in ("python", "typescript"):
        print(f"\n## Suite B — Pares funcionales ({lang})")
        print("| Config | Mean Pos | Mean HardNeg | Mean NegAll | Margen vs Neg | Margen vs Hard | Gap (minPos-maxNeg) | ROC-AUC |")
        print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for r in reports:
            b = r["suite_b"][lang]
            print(
                f"| {r['label']} | {b['mean_pos']:.4f} | {b['mean_hard_neg']:.4f} | {b['mean_neg_all']:.4f} | "
                f"{b['margin_pos_vs_neg']:.4f} | {b['margin_pos_vs_hard']:.4f} | {b['gap_min_pos_max_neg']:.4f} | {b['roc_auc']:.4f} |"
            )

    for key, title in (("suite_c1_python_50", "C1 — K=50 Python"), ("suite_c2_ts_50", "C2 — K=50 TypeScript")):
        print(f"\n## Suite {title}")
        print("| Config | MAX_TOKENS | Wall (s) | ms/cand | Trunc (%) | RSS tras run (MiB) | Peak RSS (MiB) |")
        print("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        for r in reports:
            for row in r[key]:
                print(
                    f"| {r['label']} | {row['max_tokens']} | {row['wall_s']:.2f} | "
                    f"{row['ms_per_candidate']:.1f} | {row['truncated_pct']:.1f}% | "
                    f"{row['rss_after_mib']:.1f} | {row['peak_rss_mib']:.1f} |"
                )

    print("\n## Suite C3 — Pares largos vs MAX_TOKENS")
    print("| Config | Lang | Raw tokens (A/B) | MAX_TOKENS | Cosine | Wall (s) | Trunc |")
    print("| --- | --- | --- | ---: | ---: | ---: | --- |")
    for r in reports:
        for lang in ("python", "typescript"):
            entry = r["suite_c3_long_pairs"][lang]
            for s in entry["sweep"]:
                print(
                    f"| {r['label']} | {lang} | {entry['raw_tokens_a']}/{entry['raw_tokens_b']} | "
                    f"{s['max_tokens']} | {s['score']:.4f} | {s['wall_s']:.3f} | {s['truncated']} |"
                )

    print("\n## Suite C4 — Tokens por linea no vacia")
    print("| Config | Lang | n | p50 | p75 | p90 | p99 | max | Cap lineas @512 (p90) | @1024 (p90) | @2048 (p90) |")
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for r in reports:
        for lang in ("python", "typescript"):
            c4 = r["suite_c4_stage4_coupling"][lang]
            tpl = c4["tokens_per_line"]
            caps = c4["implied_line_cap_p90"]
            print(
                f"| {r['label']} | {lang} | {c4['sample_count']} | {tpl['p50']:.1f} | {tpl['p75']:.1f} | "
                f"{tpl['p90']:.1f} | {tpl['p99']:.1f} | {tpl['max']:.1f} | "
                f"{caps['512']:.0f} | {caps['1024']:.0f} | {caps['2048']:.0f} |"
            )


def _run_orchestrator(args: argparse.Namespace) -> int:
    workload = _build_workload()
    script_path = str(Path(__file__).resolve())
    specs = [
        {
            "label": "coderank-sym",
            "cmd": [
                sys.executable,
                script_path,
                "--worker",
                "--label",
                "coderank-sym",
                "--model",
                "nomic-ai/CodeRankEmbed",
                "--pooling",
                "cls",
                "--max-tokens",
                "512,1024,2048,4096",
            ],
        },
        {
            "label": "coderank-asym",
            "cmd": [
                sys.executable,
                script_path,
                "--worker",
                "--label",
                "coderank-asym",
                "--model",
                "nomic-ai/CodeRankEmbed",
                "--pooling",
                "cls",
                "--query-prefix",
                QUERY_PREFIX_NOMIC,
                "--max-tokens",
                "512,1024,2048,4096",
            ],
        },
        {
            "label": "codesage-small-v2",
            "cmd": [
                UV_BIN,
                "run",
                "--no-project",
                "--with",
                "torch==2.14.0",
                "--with",
                "transformers>=4.45,<5",
                "--with",
                "psutil",
                "--",
                "python",
                script_path,
                "--worker",
                "--label",
                "codesage-small-v2",
                "--model",
                "codesage/codesage-small-v2",
                "--pooling",
                "mean",
                "--add-eos",
                "--trust-remote-code",
                "--max-tokens",
                "512,1024,2048",
            ],
        },
    ]

    reports: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="lab1_bench_") as tmp_dir:
        workload_path = Path(tmp_dir) / "workload.json"
        workload_path.write_text(json.dumps(workload), encoding="utf-8")

        for spec in specs:
            out_path = Path(tmp_dir) / f"{spec['label']}.json"
            cmd = [*spec["cmd"], "--workload", str(workload_path), "--out", str(out_path)]
            print(f"[orchestrator] Running {spec['label']}...", flush=True)
            t0 = time.perf_counter()
            proc = subprocess.run(cmd, check=False)
            elapsed = time.perf_counter() - t0
            if proc.returncode != 0:
                print(
                    f"[orchestrator] Worker {spec['label']} failed with code {proc.returncode}",
                    file=sys.stderr,
                )
                return proc.returncode
            print(f"[orchestrator] Finished {spec['label']} in {elapsed:.1f}s", flush=True)
            reports.append(json.loads(out_path.read_text(encoding="utf-8")))

    _print_markdown_summary(reports)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(reports, indent=2), encoding="utf-8")
        print(f"\nSaved combined JSON to {args.json_out}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark semantic code rankers (#63)")
    parser.add_argument("--worker", action="store_true", help="Internal isolated worker mode")
    parser.add_argument("--label", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--pooling", choices=("cls", "mean"), default="cls")
    parser.add_argument("--query-prefix", default="")
    parser.add_argument("--add-eos", action="store_true")
    parser.add_argument("--trust-remote-code", action="store_true")
    parser.add_argument("--max-tokens", default="512,1024,2048")
    parser.add_argument("--workload", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--json-out", default="", help="Optional path for combined JSON output")
    args = parser.parse_args()

    if args.worker:
        return _run_worker(args)
    return _run_orchestrator(args)


if __name__ == "__main__":
    raise SystemExit(main())
