"""Benchmark manual de 50 candidatos reales con el ranker semantico en CPU (#50, #63).

Uso:
    uv run python scripts/benchmark_50.py
    uv run python scripts/benchmark_50.py --check-parity
"""

from __future__ import annotations

import argparse
import ast
import os
import resource
import sys
import time
from pathlib import Path

import psutil
import torch

BACKEND_ROOT = Path(__file__).resolve().parent.parent
SRC = BACKEND_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from snippet_search.embeddings.ranker import (  # noqa: E402
    CodeRankerModel,
    _extract_hidden_states,
    _pool,
    load_ranker,
    verify_code_semantics,
)

FIXTURES_DIR = BACKEND_ROOT / "tests" / "fixtures"
CANDIDATE_COUNT = 50
PARITY_TOLERANCE = 1e-5

QUERY_SNIPPET = """\
def insert_sorted(items, value):
    for index, current in enumerate(items):
        if value < current:
            items.insert(index, value)
            return items
    items.append(value)
    return items
"""


def _load_candidates(limit: int = CANDIDATE_COUNT) -> list[str]:
    """Extrae funciones reales (>= 3 lineas) desde tests/fixtures/*.py.txt."""
    snippets: list[str] = []
    for path in sorted(FIXTURES_DIR.glob("*.py.txt")):
        source = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                segment = ast.get_source_segment(source, node)
                if segment and len(segment.splitlines()) >= 3:
                    snippets.append(segment)
                    if len(snippets) == limit:
                        return snippets
    raise RuntimeError(f"Expected {limit} real functions in {FIXTURES_DIR}, found {len(snippets)}")


def _peak_rss_mb() -> float:
    """Devuelve el pico RSS del proceso en MiB (macOS usa bytes, Linux usa KiB)."""
    ru_maxrss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return ru_maxrss / (1024 * 1024)
    return ru_maxrss / 1024


def _padded_batch_scores(query: str, snippets: list[str], ranker: CodeRankerModel) -> list[float]:
    """Baseline previo al fix de #50: un solo batch con padding a `max_tokens`."""
    query_text = f"{ranker.query_prefix}{query}" if ranker.query_prefix else query
    with torch.no_grad():
        q_enc = ranker.tokenizer(
            [query_text],
            padding="max_length",
            truncation=True,
            max_length=ranker.max_tokens,
            return_tensors="pt",
        )
        c_enc = ranker.tokenizer(
            snippets,
            padding="max_length",
            truncation=True,
            max_length=ranker.max_tokens,
            return_tensors="pt",
        )
        q_mask = q_enc.get("attention_mask", torch.ones_like(q_enc["input_ids"]))
        c_mask = c_enc.get("attention_mask", torch.ones_like(c_enc["input_ids"]))
        q_emb = _pool(
            _extract_hidden_states(ranker.model(**{k: v.to(ranker.device) for k, v in q_enc.items()})),
            q_mask.to(ranker.device),
            ranker.pooling,
            torch,
        )
        c_embs = _pool(
            _extract_hidden_states(ranker.model(**{k: v.to(ranker.device) for k, v in c_enc.items()})),
            c_mask.to(ranker.device),
            ranker.pooling,
            torch,
        )
        norm_query = torch.nn.functional.normalize(q_emb, p=2, dim=1)
        norm_code = torch.nn.functional.normalize(c_embs, p=2, dim=1)
        scores = torch.mm(norm_query, norm_code.T).squeeze(0).tolist()
    return scores if isinstance(scores, list) else [scores]


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark semantic code ranker on 50 real candidates")
    parser.add_argument(
        "--check-parity",
        action="store_true",
        help="Also run the legacy padded batch-of-50 and assert score parity < 1e-5",
    )
    args = parser.parse_args()

    candidates = _load_candidates(CANDIDATE_COUNT)
    process = psutil.Process(os.getpid())

    rss_before_model = process.memory_info().rss / (1024 * 1024)
    model = load_ranker()
    rss_after_model = process.memory_info().rss / (1024 * 1024)

    start = time.perf_counter()
    serial_scores = verify_code_semantics(QUERY_SNIPPET, candidates, model=model)
    elapsed = time.perf_counter() - start

    rss_after_run = process.memory_info().rss / (1024 * 1024)
    peak_mib = _peak_rss_mb()
    peak_gb = (peak_mib * 1024 * 1024) / (1000**3)

    print(f"Model            : {model.model_name} (pooling={model.pooling}, max_tokens={model.max_tokens})")
    print(f"Candidates       : {len(candidates)}")
    print(f"Wall time (CPU)  : {elapsed:.2f} s")
    print(f"RSS before model : {rss_before_model:.1f} MiB")
    print(f"RSS after model  : {rss_after_model:.1f} MiB")
    print(f"RSS after run    : {rss_after_run:.1f} MiB")
    print(f"Peak RSS         : {peak_mib:.1f} MiB ({peak_gb:.3f} GB)")

    if not args.check_parity:
        return 0

    batch_start = time.perf_counter()
    batch_scores = _padded_batch_scores(QUERY_SNIPPET, candidates, model)
    batch_elapsed = time.perf_counter() - batch_start

    max_abs_diff = max(abs(a - b) for a, b in zip(serial_scores, batch_scores))
    serial_order = sorted(range(len(candidates)), key=lambda i: serial_scores[i], reverse=True)
    batch_order = sorted(range(len(candidates)), key=lambda i: batch_scores[i], reverse=True)
    same_order = serial_order == batch_order

    print(f"\nLegacy batch time: {batch_elapsed:.2f} s")
    print(f"Max abs diff     : {max_abs_diff:.2e}")
    print(f"Same rank order  : {same_order}")

    if max_abs_diff >= PARITY_TOLERANCE or not same_order:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
