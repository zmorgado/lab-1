# Frame 0 — Natural Language Search & Stage-0 Grounding

**Status:** Proposal / Research Note  
**Related:** Issue #63 (TypeScript support & semantic code ranker swap)

---

## 1. Motivation

Today, LAB #1 operates **mid-loop**: a developer or coding agent already has a **Snippet**, pastes it in, and retrieves functionally similar public code from GitHub to break circular LLM self-correction.

**Frame 0** extends LAB #1 to **Stage 0 of the development workflow** — before any code has been written or a starting prompt has been given. The user describes in natural language what they want to build and optionally selects **quality emphases** (e.g. *security*, *speed/performance*, *simplicity*, *zero dependencies*). Instead of letting a coding agent invent an implementation purely from its training distribution, LAB #1 grounds the first draft in real, existing public implementations.

---

## 2. Recommended Architecture (Hybrid: HyDE + Single-Model Dual Scoring + LLM Judge)

Combine the structural advantages of **Option A** with the emphasis judgment of **Option B**, using **one single bimodal embedding model** in memory (no dual-ranker deployment needed).

```
User NL concept + target language + optional emphasis chips (Security, Speed, Simplicity...)
        │
        ▼  1 LLM call (optional / agent-side)
Throwaway Draft (structural scaffold) + Emphasis-steered Tag Pool
  (e.g. Security biases `paradigm` tags toward `timingSafeEqual`, `crypto`, `sanitize`)
        │
        ▼  User confirms/edits Tag Pool (existing Step 2)
Existing GitHub Search (serial) + Dedupe/Private Filter + tree-sitter AST Isolation
        │  ≤20 Candidate Files → ≤50 clean Candidate Subtrees
        ▼
Stage 5: Single Bimodal Ranker (1 model in RAM, on-demand, no vector store)
  Dual Cosine Scoring: NL intent_scores + draft code_scores → Top 10
        │
        ▼  1 LLM Judge call (evolution of POST /api/search/explain)
Evaluate Top 10 Candidate Subtrees against user's concept + chosen emphasis
  → flags security/speed tradeoffs, highlights key lines, picks/reranks best references
        │
        ▼  (optional final step / returned to user's coding agent)
Enrich or rewrite draft grounded in the winning real-world implementation(s)
```

### Where Quality Emphases Act (Two Leverage Points)

1. **Upstream (Retrieval steering):** Emphasis chips steer the LLM-generated `paradigm` and `conceptual` tags toward concrete defensive or high-performance APIs/idioms so relevant repositories enter the top 20 **Candidate Files**.
2. **Downstream (LLM Judge):** Once `tree-sitter` and Stage 5 narrow hundreds of raw snippets down to the top ~10 clean **Candidate Subtrees**, a single stateless LLM call (extending `POST /api/search/explain`) evaluates each survivor against the user's natural-language concept and chosen emphasis before any code enrichment or rewrite happens.

---

## 4. Stage 5 Compute Flow (Single Bimodal Ranker)

Both candidate models shortlisted in **#63** — `nomic-ai/CodeRankEmbed` (~137M, MIT, 8,192 tokens) and `codesage/codesage-small-v2` (~130M, Apache 2.0, 2,048 tokens) — are **bimodal**: they project both natural language and code into the **same 768-dimensional vector space**.

### Bimodal vs. Asymmetric Prompting

- **Bimodal:** The model embeds both natural-language text and source code into one shared vector space.
- **Asymmetric (`CodeRankEmbed`):** During training on CoRNStack, the query side used an instruction prefix (`"Represent this query for searching relevant code: "`) while the document side was raw code. (`codesage/codesage-small-v2` is symmetric and requires no prefix.)

Because LAB #1's `Ranker` contract in `pipeline.py` is already shaped asymmetrically (`Callable[[str, list[str]], list[float]]`), any query prefix stays encapsulated inside `embeddings/`.

### Exact Tensor Flow (Only 1 Extra Sequence)

For $K \le 50$ **Candidate Subtrees** $[c_1, \dots, c_K]$, a throwaway `draft_code`, and `user_nl_concept`:

1. **Embed the $K$ candidates once** (document side, raw code, no prefix):
   $$\text{encode}([c_1, \dots, c_K]) \xrightarrow{\text{L2 norm}} C \in \mathbb{R}^{K \times 768}$$

2. **Embed both queries** into the same 768-dim space (query side, applying the model's query prefix if asymmetric):
   - $q_{\text{nl}} = \text{PREFIX} + \text{user\_nl\_concept}$
   - $q_{\text{draft}} = \text{PREFIX} + \text{draft\_code}$

   $$\text{encode}([q_{\text{nl}}, q_{\text{draft}}]) \xrightarrow{\text{L2 norm}} Q \in \mathbb{R}^{2 \times 768}$$

3. **Compute both cosine similarity vectors in one matrix multiply:**
   $$S = Q \cdot C^T \in \mathbb{R}^{2 \times K}$$
   - `S[0]` → **`intent_scores`**: cosine similarity of the user's natural-language concept against all $K$ candidates.
   - `S[1]` → **`draft_scores`**: cosine similarity of the draft code against all $K$ candidates.

Total sequences encoded: **$K + 2 \le 52$** (only 1 extra sequence compared to standard code-to-code search).

### Combining `intent_scores` and `draft_scores`

Raw text-to-code cosines typically sit in a lower numeric range (e.g. `0.45–0.70`) than code-to-code cosines (e.g. `0.70–0.92`) because two code snippets share syntax tokens that natural language does not. Naive raw averaging can let `draft_scores` dominate and reintroduce anchoring bias.

Three scale-safe options:

1. **Reciprocal Rank Fusion (RRF — recommended):** Rank the $K$ candidates separately by `intent_scores` ($\text{rank}_{\text{nl}}$) and `draft_scores` ($\text{rank}_{\text{draft}}$), then combine ranks:
   $$\text{score}_i = \frac{w_{\text{nl}}}{k + \text{rank}_{\text{nl}}(i)} + \frac{w_{\text{draft}}}{k + \text{rank}_{\text{draft}}(i)}$$
   with $w_{\text{nl}} > w_{\text{draft}}$ so user intent outweighs the synthetic draft. Scale-free and requires no score calibration.
2. **Normalized weighted blend:** Z-score or min-max normalize each row across the $K$ candidates before taking a weighted sum.
3. **Pure intent ranking:** Use the draft strictly as the Stage 1–4 scaffold (AST tags + `tree-sitter` pruning) and rank Stage 5 solely by `intent_scores` (`S[0]`), eliminating draft bias completely ($K + 1$ sequences).

---

## 5. Architectural Invariants Preserved

- **No vector store:** All embeddings remain on-demand and discarded after the search.
- **One cached model per process:** No multi-ranker memory overhead.
- **Retrieval & AST stages untouched:** Serial GitHub queries, `sha` deduplication, private repo exclusion, `MAX_CANDIDATE_FILES = 20`, `tree-sitter` isolation, and `MAX_EMBEDDED_SUBTREES = 50` remain unchanged.
- **LLM remains modular:** Retrieval and semantic ranking continue to work cleanly without blocking on the LLM judge/synthesis step.

---

## 6. Tie-In to Issue #63

During the Stage 5 ranker verification pass for **#63** (`CodeRankEmbed` vs. `codesage/codesage-small-v2`), include **5–10 natural-language-to-code pairs** alongside the Python and TypeScript code-to-code pairs (testing `CodeRankEmbed` both prefixed and unprefixed on code-to-code). That validates the chosen model for both #63 and Frame 0 in a single benchmark.
