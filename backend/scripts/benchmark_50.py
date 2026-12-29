"""Benchmark manual de 50 candidatos reales con UniXcoder en CPU (#50).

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

from snippet_search.embeddings.encoder_only_VE import (  # noqa: E402
    MAX_TOKENS,
    verify_code_semantics,
)
from snippet_search.embeddings.unixcoder import UniXcoder  # noqa: E402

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


def _padded_batch_scores(query: str, snippets: list[str], model: UniXcoder) -> list[float]:
    """Baseline previo al fix de #50: un solo batch con padding a 1023 tokens."""
    with torch.no_grad():
        query_tokens = model.tokenize(
            [query], max_length=MAX_TOKENS, mode="<encoder-only>", padding=True
        )
        code_tokens = model.tokenize(
            snippets, max_length=MAX_TOKENS, mode="<encoder-only>", padding=True
        )
        _, query_emb = model(torch.tensor(query_tokens, dtype=torch.long))
        _, code_embs = model(torch.tensor(code_tokens, dtype=torch.long))
        norm_query = torch.nn.functional.normalize(query_emb, p=2, dim=1)
        norm_code = torch.nn.functional.normalize(code_embs, p=2, dim=1)
        scores = torch.mm(norm_query, norm_code.T).squeeze(0).tolist()
    return scores if isinstance(scores, list) else [scores]


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark UniXcoder on 50 real candidates")
    parser.add_argument(
        "--check-parity",
        action="store_true",
        help="Also run the legacy padded batch-of-50 and assert score parity < 1e-5",
    )
    args = parser.parse_args()

    candidates = _load_candidates(CANDIDATE_COUNT)
    process = psutil.Process(os.getpid())
    model_name = os.environ.get("UNIXCODER_MODEL", "").strip() or "microsoft/unixcoder-base"

    rss_before_model = process.memory_info().rss / (1024 * 1024)
    model = UniXcoder(model_name).to(torch.device("cpu"))
    model.eval()
    rss_after_model = process.memory_info().rss / (1024 * 1024)

    start = time.perf_counter()
    serial_scores = verify_code_semantics(QUERY_SNIPPET, candidates, model=model)
    elapsed = time.perf_counter() - start

    rss_after_run = process.memory_info().rss / (1024 * 1024)
    peak_mib = _peak_rss_mb()
    peak_gb = (peak_mib * 1024 * 1024) / (1000**3)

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
