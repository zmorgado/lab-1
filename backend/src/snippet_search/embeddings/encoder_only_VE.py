import os

import torch
from .unixcoder import UniXcoder

MAX_TOKENS = 1023


def _resolve_device(model) -> torch.device:
    """Detecta el device del modelo ya cargado, o elige cuda/cpu por defecto."""
    if model is not None:
        params = getattr(model, "parameters", None)
        if callable(params):
            first = next(params(), None)
            if first is not None and hasattr(first, "device"):
                return first.device
    return torch.device("cuda" if torch.cuda.is_available() else "cpu")


def verify_code_semantics(query: str, code_snippets: list, model=None) -> list:
    """Calcula la similitud coseno entre un snippet y sus candidatos con UniXcoder.

    Codifica la query una sola vez y cada candidato de a uno, sin padding a
    `max_length`, para evitar los picos cuadraticos de atencion (#50).

    Parametros:
        query        : Snippet de referencia (string).
        code_snippets: Lista de snippets candidatos a comparar.
        model        : Instancia opcional de UniXcoder precargada. Si es None,
                       se carga desde `UNIXCODER_MODEL` o Hugging Face.
    """
    if not code_snippets:
        return []

    # 1. Seleccionar device (o respetar el del modelo recibido)
    device = _resolve_device(model)

    # 2. Cargar el modelo solo si no fue inyectado
    if model is None:
        model_name = (
            os.environ.get("UNIXCODER_MODEL", "").strip() or "microsoft/unixcoder-base"
        )
        model = UniXcoder(model_name).to(device)
        model.eval()

    # 3. Codificar query y candidatos en modo <encoder-only>, de a uno y sin padding
    #    max_length=1023 es el maximo que soporta el modelo (buffer de bias 1024)
    with torch.no_grad():
        query_tokens = model.tokenize(
            [query], max_length=MAX_TOKENS, mode="<encoder-only>", padding=False
        )
        query_ids = torch.tensor(query_tokens, dtype=torch.long, device=device)
        _, query_emb = model(query_ids)
        norm_query = torch.nn.functional.normalize(query_emb, p=2, dim=1)

        scores: list[float] = []
        for snippet in code_snippets:
            code_tokens = model.tokenize(
                [snippet], max_length=MAX_TOKENS, mode="<encoder-only>", padding=False
            )
            code_ids = torch.tensor(code_tokens, dtype=torch.long, device=device)
            _, code_emb = model(code_ids)
            norm_code = torch.nn.functional.normalize(code_emb, p=2, dim=1)
            scores.append(float(torch.mm(norm_query, norm_code.T).item()))

    return scores
