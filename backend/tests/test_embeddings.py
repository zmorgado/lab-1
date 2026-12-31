"""Tests unitarios del ranker semantico sin descargar pesos (#50, #63)."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
import torch

from snippet_search.embeddings.ranker import (
    DEFAULT_MODEL,
    MAX_TOKENS,
    CodeRankerModel,
    Pooling,
    _pool,
    profile_for,
    verify_code_semantics,
)

PAD_TOKEN_ID = 1


class FakeTokenizer:
    """Tokenizer deterministico que registra cada llamada sin usar Hugging Face."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def __call__(
        self,
        text: str | list[str],
        *,
        padding: bool | str = False,
        truncation: bool = True,
        max_length: int = MAX_TOKENS,
        return_tensors: str = "pt",
    ) -> dict[str, torch.Tensor]:
        assert return_tensors == "pt"
        items = [text] if isinstance(text, str) else list(text)
        self.calls.append(
            {
                "texts": items,
                "padding": padding,
                "truncation": truncation,
                "max_length": max_length,
            }
        )
        rows: list[list[int]] = []
        masks: list[list[int]] = []
        for item in items:
            ids = [2 + (ord(ch) % 6) for ch in item]
            if truncation:
                ids = ids[: max_length - 2]
            seq = [2] + ids + [5]
            mask = [1] * len(seq)
            if padding == "max_length":
                pad_len = max_length - len(seq)
                seq = seq + [PAD_TOKEN_ID] * pad_len
                mask = mask + [0] * pad_len
            elif padding is True:
                pass
            rows.append(seq)
            masks.append(mask)
        if padding is True:
            target = max(len(r) for r in rows)
            for row, mask in zip(rows, masks):
                pad_len = target - len(row)
                row.extend([PAD_TOKEN_ID] * pad_len)
                mask.extend([0] * pad_len)
        return {
            "input_ids": torch.tensor(rows, dtype=torch.long),
            "attention_mask": torch.tensor(masks, dtype=torch.long),
        }


class FakeEncoderModel:
    """Encoder deterministico que devuelve estados ocultos por token sin padding."""

    def __init__(self) -> None:
        self.forward_shapes: list[tuple[int, ...]] = []
        self._table = torch.tensor(
            [
                [0.0, 0.0, 0.0, 0.0],
                [99.0, -99.0, 99.0, -99.0],  # pad: no debe entrar en mean pooling
                [1.0, 0.2, 0.0, 0.1],
                [0.1, 1.0, 0.3, 0.0],
                [0.2, 0.1, 1.0, 0.4],
                [0.0, 0.3, 0.2, 1.0],
                [0.7, 0.7, 0.1, 0.2],
                [0.3, 0.1, 0.8, 0.5],
            ],
            dtype=torch.float32,
        )

    def __call__(
        self,
        input_ids: torch.Tensor,
        attention_mask: torch.Tensor | None = None,
    ) -> SimpleNamespace:
        self.forward_shapes.append(tuple(input_ids.shape))
        # El primer token varia levemente segun la suma de tokens reales para distinguir CLS
        hidden = self._table[input_ids].clone()
        if attention_mask is not None:
            real_count = attention_mask.sum(dim=1, keepdim=True).to(hidden.dtype)
            hidden[:, 0, 0] = hidden[:, 0, 0] + (real_count.squeeze(-1) * 0.05)
        return SimpleNamespace(last_hidden_state=hidden)


def _make_ranker(
    *,
    pooling: Pooling = "cls",
    max_tokens: int = MAX_TOKENS,
    query_prefix: str = "",
) -> tuple[CodeRankerModel, FakeTokenizer, FakeEncoderModel]:
    tokenizer = FakeTokenizer()
    encoder = FakeEncoderModel()
    ranker = CodeRankerModel(
        tokenizer=tokenizer,
        model=encoder,
        device=torch.device("cpu"),
        max_tokens=max_tokens,
        pooling=pooling,
        query_prefix=query_prefix,
        model_name="fake/model",
    )
    return ranker, tokenizer, encoder


def _padded_batch_scores(
    query: str, snippets: list[str], ranker: CodeRankerModel
) -> list[float]:
    query_text = f"{ranker.query_prefix}{query}" if ranker.query_prefix else query
    q_enc = ranker.tokenizer(
        [query_text],
        padding="max_length",
        truncation=True,
        max_length=ranker.max_tokens,
    )
    c_enc = ranker.tokenizer(
        snippets,
        padding="max_length",
        truncation=True,
        max_length=ranker.max_tokens,
    )
    with torch.no_grad():
        q_out = ranker.model(**q_enc)
        c_out = ranker.model(**c_enc)
        q_emb = _pool(q_out.last_hidden_state, q_enc["attention_mask"], ranker.pooling, torch)
        c_emb = _pool(c_out.last_hidden_state, c_enc["attention_mask"], ranker.pooling, torch)
    norm_query = torch.nn.functional.normalize(q_emb, p=2, dim=1)
    norm_code = torch.nn.functional.normalize(c_emb, p=2, dim=1)
    scores = torch.mm(norm_query, norm_code.T).squeeze(0).tolist()
    return scores if isinstance(scores, list) else [scores]


def test_profile_for_uses_native_nomic_and_remote_codesage() -> None:
    nomic = profile_for(DEFAULT_MODEL)
    assert nomic.pooling == "cls"
    assert nomic.add_eos_token is False
    assert nomic.default_query_prefix == ""
    assert nomic.trust_remote_code is False

    codesage = profile_for("codesage/codesage-small-v2")
    assert codesage.pooling == "mean"
    assert codesage.add_eos_token is True
    assert codesage.trust_remote_code is True

    custom = profile_for("org/custom-encoder")
    assert custom.pooling == "mean"
    assert custom.add_eos_token is False
    assert custom.trust_remote_code is False


def test_verify_code_semantics_returns_empty_list_when_there_are_no_candidates() -> None:
    ranker, tokenizer, encoder = _make_ranker()

    assert verify_code_semantics("def f():\n    return 1\n", [], model=ranker) == []
    assert tokenizer.calls == []
    assert encoder.forward_shapes == []


def test_verify_code_semantics_encodes_query_once_and_candidates_one_at_a_time_without_padding() -> (
    None
):
    ranker, tokenizer, encoder = _make_ranker()
    query = "def add(a, b): return a + b"
    candidates = [
        "x = 1",
        "def longer_helper(alpha, beta, gamma): return alpha * beta + gamma",
        "y",
    ]

    scores = verify_code_semantics(query, candidates, model=ranker)

    assert len(scores) == len(candidates)
    assert len(tokenizer.calls) == 1 + len(candidates)
    assert len(encoder.forward_shapes) == 1 + len(candidates)

    for call in tokenizer.calls:
        assert len(call["texts"]) == 1
        assert call["padding"] is False
        assert call["truncation"] is True
        assert call["max_length"] == MAX_TOKENS

    for shape in encoder.forward_shapes:
        assert shape[0] == 1
        assert shape[1] < MAX_TOKENS


@pytest.mark.parametrize("pooling", ["cls", "mean"])
def test_verify_code_semantics_matches_padded_batch_scores_and_ranking_order(
    pooling: Pooling,
) -> None:
    query = "def insert_sorted(items, value): return sorted(items + [value])"
    candidates = [
        "a = 1",
        "def sort_values(xs): return sorted(xs)",
        "def helper(x, y, z): return (x, y, z) * 4",
        query,
    ]
    serial_ranker, _, _ = _make_ranker(pooling=pooling)
    batch_ranker, _, _ = _make_ranker(pooling=pooling)

    serial_scores = verify_code_semantics(query, candidates, model=serial_ranker)
    batch_scores = _padded_batch_scores(query, candidates, batch_ranker)

    assert len(serial_scores) == len(batch_scores)
    for serial, batch in zip(serial_scores, batch_scores):
        assert abs(serial - batch) < 1e-6

    serial_order = sorted(range(len(candidates)), key=lambda i: serial_scores[i], reverse=True)
    batch_order = sorted(range(len(candidates)), key=lambda i: batch_scores[i], reverse=True)
    assert serial_order == batch_order


def test_query_prefix_is_prepended_only_to_the_query() -> None:
    prefix = "Represent this query for searching relevant code: "
    ranker, tokenizer, _ = _make_ranker(query_prefix=prefix)
    query = "const add = (a: number, b: number) => a + b"
    candidate = "function sum(x: number, y: number) { return x + y; }"

    verify_code_semantics(query, [candidate], model=ranker)

    assert tokenizer.calls[0]["texts"] == [f"{prefix}{query}"]
    assert tokenizer.calls[1]["texts"] == [candidate]


def test_embed_normalizes_vectors_and_warns_when_truncated(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ranker, _, _ = _make_ranker(pooling="cls", max_tokens=16)

    with caplog.at_level(logging.WARNING, logger="snippet_search.embeddings.ranker"):
        vec = ranker.embed("x" * 80, is_query=False)

    assert abs(float(torch.linalg.vector_norm(vec).item()) - 1.0) < 1e-6
    assert any("truncated at max_tokens=16" in record.message for record in caplog.records)
