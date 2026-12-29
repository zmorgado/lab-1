"""Tests unitarios de `verify_code_semantics` sin descargar pesos de UniXcoder (#50)."""

from __future__ import annotations

import torch

from snippet_search.embeddings.encoder_only_VE import MAX_TOKENS, verify_code_semantics

PAD_TOKEN_ID = 1


class FakeUniXcoder:
    """Dobles livianos de tokenizador y forward deterministico con mean pooling."""

    def __init__(self) -> None:
        self.tokenize_calls: list[dict[str, object]] = []
        self.forward_shapes: list[tuple[int, ...]] = []
        # Embeddings fijos de 4 dimensiones por token id para validar paridad matematica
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

    def tokenize(
        self,
        inputs: list[str],
        mode: str = "<encoder-only>",
        max_length: int = 512,
        padding: bool = False,
    ) -> list[list[int]]:
        self.tokenize_calls.append(
            {
                "inputs": list(inputs),
                "mode": mode,
                "max_length": max_length,
                "padding": padding,
            }
        )
        rows: list[list[int]] = []
        for text in inputs:
            ids = [2 + (ord(ch) % 6) for ch in text][: max_length - 4]
            seq = [2, 3, 4] + ids + [5]
            if padding:
                seq = seq + [PAD_TOKEN_ID] * (max_length - len(seq))
            rows.append(seq)
        return rows

    def __call__(self, source_ids: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        self.forward_shapes.append(tuple(source_ids.shape))
        mask = source_ids.ne(PAD_TOKEN_ID)
        token_embeddings = self._table[source_ids]
        sentence_embeddings = (token_embeddings * mask.unsqueeze(-1)).sum(
            dim=1
        ) / mask.sum(dim=-1, keepdim=True)
        return token_embeddings, sentence_embeddings


def _padded_batch_scores(
    query: str, snippets: list[str], model: FakeUniXcoder
) -> list[float]:
    query_tokens = model.tokenize(
        [query], max_length=MAX_TOKENS, mode="<encoder-only>", padding=True
    )
    code_tokens = model.tokenize(
        snippets, max_length=MAX_TOKENS, mode="<encoder-only>", padding=True
    )
    with torch.no_grad():
        _, query_emb = model(torch.tensor(query_tokens, dtype=torch.long))
        _, code_embs = model(torch.tensor(code_tokens, dtype=torch.long))
    norm_query = torch.nn.functional.normalize(query_emb, p=2, dim=1)
    norm_code = torch.nn.functional.normalize(code_embs, p=2, dim=1)
    scores = torch.mm(norm_query, norm_code.T).squeeze(0).tolist()
    return scores if isinstance(scores, list) else [scores]


def test_verify_code_semantics_returns_empty_list_when_there_are_no_candidates() -> None:
    model = FakeUniXcoder()

    assert verify_code_semantics("def f():\n    return 1\n", [], model=model) == []
    assert model.tokenize_calls == []
    assert model.forward_shapes == []


def test_verify_code_semantics_encodes_query_once_and_each_candidate_one_at_a_time_without_padding() -> (
    None
):
    model = FakeUniXcoder()
    query = "def add(a, b): return a + b"
    candidates = ["x = 1", "def longer_helper(alpha, beta, gamma): return alpha * beta + gamma", "y"]

    scores = verify_code_semantics(query, candidates, model=model)

    assert len(scores) == len(candidates)
    assert len(model.tokenize_calls) == 1 + len(candidates)
    assert len(model.forward_shapes) == 1 + len(candidates)

    for call in model.tokenize_calls:
        assert len(call["inputs"]) == 1
        assert call["mode"] == "<encoder-only>"
        assert call["max_length"] == MAX_TOKENS
        assert call["padding"] is False

    # Cada forward recibe un batch de 1 y su largo real (muy menor a 1023)
    for shape in model.forward_shapes:
        assert shape[0] == 1
        assert shape[1] < MAX_TOKENS


def test_verify_code_semantics_matches_padded_batch_scores_and_ranking_order() -> None:
    query = "def insert_sorted(items, value): return sorted(items + [value])"
    candidates = [
        "a = 1",
        "def sort_values(xs): return sorted(xs)",
        "def helper(x, y, z): return (x, y, z) * 4",
        query,
    ]
    serial_model = FakeUniXcoder()
    batch_model = FakeUniXcoder()

    serial_scores = verify_code_semantics(query, candidates, model=serial_model)
    batch_scores = _padded_batch_scores(query, candidates, batch_model)

    assert len(serial_scores) == len(batch_scores)
    for serial, batch in zip(serial_scores, batch_scores):
        assert abs(serial - batch) < 1e-6

    serial_order = sorted(range(len(candidates)), key=lambda i: serial_scores[i], reverse=True)
    batch_order = sorted(range(len(candidates)), key=lambda i: batch_scores[i], reverse=True)
    assert serial_order == batch_order
