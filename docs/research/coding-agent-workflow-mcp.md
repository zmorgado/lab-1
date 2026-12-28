# Coding Agent Workflows, the `lab-1` MCP, and Private-Repo Research

Research note analyzing how modern coding agents execute tasks, where `lab-1` fits both **inside** the agent loop (MCP) and **outside** it (third-party audit instance), and how the same pipeline could extend to private enterprise codebases via Sourcegraph / Zoekt.

> Status: **Research stage** — framing `lab-1`'s core evolution as an **MCP around GitHub** (evaluating both in-loop and third-party audit tracks), with **Sourcegraph** positioned as a future **v3.0 expansion** for private enterprise codebases.

### Version Framing

| Version | Scope | Search Backend | Delivery Surface |
| :--- | :--- | :--- | :--- |
| **v1.0 (Current)** | Manual snippet search & tag confirmation | Public GitHub (`search/code`) | Web UI (`frontend/` + `backend/`) |
| **v2.0 (Core MCP)** | Automated agent grounding & audit around GitHub (Tracks A & B) | Public GitHub (`search/code`) | MCP server + optional async PR audit instance |
| **v3.0 (Expansion)** | Private enterprise repos, multi-host search & internal golden-repo audits | **Sourcegraph** (or self-hosted **Zoekt**) | On-prem / VPC MCP & CI audit sidecar |

---

## 1. Motive: Breaking Self-Referential Cycles

Modern coding agents perform strongly on a first pass, yet repeatedly stall in **self-referential cycles** (model-distribution tunnel vision)—the exact problem framed in [`README.md`](../../README.md#objective):

1. **Debugging cycles:** A test fails, the agent patches a symptom, another case breaks, and it patches again. Because its own flawed draft sits inside the context window (anchoring every subsequent token) and every rewrite is sampled from the same model weights, the agent orbits its initial design instead of questioning it.
2. **Architectural changes & refactors:** When asked to redesign, harden, or rethink a module, the model critiques and regenerates from the same probability distribution. Even when it writes unit tests to verify the refactor, those tests inherit the same blind spots because the same model wrote both.

**What `lab-1` changes:** Instead of asking the model for *another generated proposal*, `lab-1` injects **external, field-tested evidence** into the context—real code from other repositories that solves the *same problem differently* (matched by functional similarity via AST isolation + UniXcoder embeddings, not just shared wording). That shifts the agent's job from *"guess what might be wrong with my own code"* to *"compare my code against concrete, working alternatives."*

---

## 2. How Coding Agents Work: Two Zoom Levels

### 2.1 The Mechanical Loop (The Agent Harness)

An LLM does not loop on its own. The **harness** (Claude Code, Cursor, Codex CLI, Windsurf, Cline, etc.) wraps the model in a persistent `while` loop:

```mermaid
flowchart TD
    A["1. Context Assembly (System prompt + Pinned rules + MCP schemas + History)"] --> B["2. LLM Turn (Reasoning + Decision)"]
    B -->|"Outputs tool_use"| C["3. Permission Gate & PreToolUse Hooks"]
    B -->|"Final text (end_turn)"| Z["Exit to Human"]
    C --> D["4. Tool Execution (Local OS / Shell / MCP RPC)"]
    D --> E["5. PostToolUse Hooks & Observation (Append tool_result)"]
    E --> F["6. Context Compaction (Truncate/Summarize if near window limit)"]
    F --> A
```

**Operational implications for MCP design:**
- Every MCP call costs a full loop turn and appends its payload to conversation history until compaction.
- Returning verbose outputs or too many candidates accelerates context bloat and compaction—degrading reasoning on later turns. MCP responses should stay tight (e.g., 3–5 ranked subtrees, not 20 raw files).

---

### 2.2 The 5 Nested Engineering Loops

Inside that single mechanical loop, coding agents move through **five behavioral sub-loops** with distinct cadences and failure modes:

| Loop | Mode & Cadence | What Happens | Typical Failure Mode |
| :--- | :--- | :--- | :--- |
| **1. Exploration** | Read-only · Fast | `glob` → `grep`/LSP → `read_file` → trace imports/callers; optionally call docs MCPs (e.g., Context7) or spawn an Explorer subagent. | Under-exploring (reinventing an existing helper) or flooding context with irrelevant files. |
| **2. Planning** | Read-only · Human-gated | Synthesize architecture, interfaces, file changes, and test plan (Plan Mode) before mutating code. | Committing to a brittle design on unfamiliar or complex domains without external reference patterns. |
| **3. Micro-Edit** | Write · Milliseconds–seconds | Apply targeted patches (`edit_file`) → immediate LSP diagnostics, `mypy`/`tsc`, or formatter hooks → fix syntax/types. | Fast and local; too granular for slow/rate-limited external searches. |
| **4. Verify–Debug–Repair** | Execute + Write · Iterative | Run `pytest`/scripts → read stack trace → hypothesize → patch → re-run. | **Self-referential circular loop:** patching symptoms around a broken design while failed traces saturate context. |
| **5. Review & Hardening** | Audit + Polish · Pre-handoff | Inspect `git diff`, run a fresh **Reviewer Subagent** (clean context, no sunk-cost bias), harden edge cases, hand off to human. | **Shared blind spots:** passing tests only verify edge cases the authoring model thought to write. |

### 2.3 Control Layers That Trigger Tools Inside the Loop

LLMs are overconfident when stuck; registering an MCP tool alone rarely makes an agent call it reliably. Modern harnesses combine four control mechanisms:

1. **MCP Tool Description (Soft trigger):** Explicit heuristics defining *when* to invoke and *when not* to invoke.
2. **Rules & Skills (`CLAUDE.md`, `.cursor/rules`, `SKILL.md`):** Workflow playbooks binding the MCP to specific phases (e.g., `/debug`, `/refactor`, `/review`).
3. **Lifecycle Hooks (`PreToolUse`, `PostToolUse`, `Stop`):** Deterministic runtime scripts—e.g., counting consecutive test failures on the same function and injecting a system nudge on failure #2.
4. **Subagents:** Isolated loops with fresh context windows (e.g., a Reviewer/Grounding subagent) returning distilled findings to the main loop.

---

## 3. Where `lab-1` Fits in the Workflow

Three architectural properties of `lab-1` ([`BACKEND.md`](../../BACKEND.md), [`pipeline.py`](../../backend/src/snippet_search/pipeline.py)) define its natural insertion points:
- **Snippet-anchored:** `ast_grep_tags` and `ast_subtrees` require a real Python function/class with a body—not a natural-language query or empty stub.
- **Scarce public GitHub budget:** `search/code` is capped at **10 requests/minute** shared per token, and a full LLM-tagged run spends up to **3 serial queries** (~3 searches/min max) plus up to 20 file fetches and UniXcoder ranking.
- **Composable pipeline boundaries already exist:** `prepare_search()` runs tag extraction/planning synchronously with zero GitHub/Gemini spend, and `rank_candidates()` runs AST isolation + UniXcoder independently of the search backend.

```mermaid
flowchart TD
    U["User Task"] --> L1["1. Exploration Loop (Read codebase)"]
    L1 --> L2["2. Planning Loop (Read-only)"]
    L2 -->|"Track A2: Refactoring existing code"| MCP2["lab-1 MCP: Benchmark existing function before redesign"]
    MCP2 --> L2
    L2 --> L3["3. Micro-Edit Loop (Patch + LSP/Lint)"]
    L3 --> L4["4. Verify Loop (Run tests)"]
    L4 -->|"Fail"| CHK{"Failed >= 2x on same unit?"}
    CHK -->|"No"| L3
    CHK -->|"Yes — Track A1: Circuit Breaker"| MCP1["lab-1 MCP: Break self-referential debug loop"]
    MCP1 --> L3
    L4 -->|"Pass"| L5["5. Pre-Handoff Self-Review / Subagent"]
    L5 -->|"Track A3: Non-trivial new logic"| MCP3["lab-1 MCP: Harden edge cases vs. field-tested code"]
    MCP3 --> L5
    L5 --> PR["Pull Request / Human Handoff"]
    PR --> AUDIT["6. Third-Party Audit Instance (CI / Independent Reviewer)"]
    AUDIT -->|"Track B: Evidence-based PR audit"| MCP4["lab-1 MCP: Grounded comparison on complex diff hunks"]
```

**Anti-patterns to avoid:**
- **Greenfield prompt intake (Loop 1–2):** No concrete snippet exists yet; documentation MCPs (Context7) or web search fit better.
- **Blind `PostToolUse` edit hooks (Loop 3):** Exhausts GitHub's 10/min rate limit immediately and runs on half-written code.
- **Trivial CRUD / app-specific glue:** Public repos rarely offer meaningful structural alternatives for domain boilerplate.

---

## 4. Two Parallel Research Tracks

At the research stage, both integration models are worth evaluating side by side—they reuse the exact same `lab-1` core pipeline while testing different latency, trigger, and UX trade-offs.

### Track A: Interactive Coding-Agent MCP (In-Loop)

Embeds `lab-1` directly inside the developer's active agent session (Claude Code, Cursor, Cline, etc.) at three selective hook-ins:

1. **Debugging Circuit Breaker (Loop 4 — highest ROI):** Fires after **2+ failed fix attempts** on the same function/error, or oscillating test failures. Concrete code exists, circularity is confirmed, and low frequency respects rate limits.
2. **Architectural / Refactor Planning (Loop 2):** Fires when redesigning an **existing** non-trivial function/class—benchmarking field-tested alternatives *before* edits begin.
3. **Post-Draft Hardening (Loop 5 / Reviewer Subagent):** Fires selectively after tests pass on complex, reusable logic (parsers, retries, concurrency, caching, AST/data transforms) to surface edge cases missed by same-model tests.

**Key MCP design hypotheses to test in Track A:**
- **Skip `lab-1`'s internal Gemini calls by default:** When a frontier coding agent is the caller, *it already has stronger reasoning and full repo context* than a standalone Gemini call. Letting the agent supply/curate `tags` directly (via `prepare_search` → `search`) and inspect the raw ranked code saves latency, tokens, and Gemini quota.
- **Small default payload (`max_results=3..5`):** Keeps MCP responses compact inside the agent's context window.
- **Explicit rate-limit / empty-result telemetry:** Surface `X-RateLimit-Remaining`, `Retry-After`, and actionable prose on empty results so the agent doesn't burn quota retrying blindly.
- **Trigger reliability:** Measure whether soft tool descriptions + skills are enough, or whether a deterministic `PostToolUse` failure-counter hook is required to reliably break Loop 4 stalls.

---

### Track B: Third-Party Audit Instance (Async / Out-of-Loop)

Places `lab-1` **outside** the authoring agent's loop as an independent verification layer—e.g., a CI quality gate, automated PR audit bot, or external architecture/security review service.

**Why this track is structurally distinct from Track A:**
1. **Zero shared-context bias:** Evaluates only the final PR diff (extracted functions/classes) cold, with none of the authoring session's sunk-cost anchoring.
2. **Evidence-backed findings instead of "LLM opinion vs. LLM opinion":** Standard AI PR reviewers run one LLM over another LLM's diff and generate high-noise prose. Backed by `lab-1`, the audit instance grounds each finding in **ranked, concrete reference implementations**:
   > *"Function `retry_with_backoff` (48 lines) retries synchronously without jitter or max-elapsed caps. Compare against these 3 functionally similar field-tested implementations showing monotonic deadlines and cancellation guards."*
3. **Async-friendly latency & budget profile:** Running on PR open / ready-for-review against functions above a complexity or risk threshold (e.g., >25 lines, high cyclomatic complexity, or sensitive paths like auth, parsing, concurrency, I/O) absorbs multi-second UniXcoder latency and rate limits far more gracefully than an interactive editor loop.
4. **Architectural drift & reinvention detection:** Flags when a developer or coding agent hand-rolls a custom routine that already has a battle-tested public or internal equivalent.

**Key questions to test in Track B:**
- **Diff-to-snippet extraction:** Reliably isolating touched functions/classes from a git diff with tree-sitter and filtering out trivial wrappers.
- **Signal-to-noise ratio:** Defining similarity/complexity thresholds so audit comments only post when the retrieved reference reveals a genuine gap (missing guard, simpler stdlib idiom, bug pattern), not stylistic nitpicks.
- **Human vs. agent consumption:** Whether the audit posts PR review comments for humans, or emits structured machine-readable findings that trigger a follow-up fix pass by a coding agent.

---

## 5. v3.0 Expansion: Private Companies & Enterprise Repos via Sourcegraph

While `lab-1` focuses on implementing an **MCP around public GitHub** (dropping private hits in [`results.py`](../../backend/src/snippet_search/results.py)), expanding the search layer to **Sourcegraph** in a **v3.0 release** opens a direct B2B path: **deploying `lab-1` inside a company's VPC/on-prem environment to ground coding agents and PR audits against the organization's own private repositories.**

### What Sourcegraph Brings to v3.0
Sourcegraph is the standard internal code-search platform across mid-to-large engineering organizations:
- **Multi-platform indexing:** Indexes GitHub, GitLab, Bitbucket, and Perforce in a single unified, ACL-aware index.
- **Regex & structural search:** Fast trigram-backed regex search (via **Zoekt**) plus syntax-aware structural search (**Comby**) that respects balanced delimiters, strings, and comments.
- **Cross-repo code intelligence:** Jump-to-definition and find-all-references across repositories (via **SCIP** indices and Ctags).

Where Sourcegraph stops—and where `lab-1` v3.0 plugs in—is **snippet-to-snippet functional equivalence**: Sourcegraph excels when you know the tokens, regex, or structural shape to search for, whereas `lab-1` takes an arbitrary function written by an agent and ranks functionally equivalent internal code with completely different naming or implementation.

### Why Enterprises Have This Problem
- **Public LLMs don't know internal patterns:** Coding agents frequently enter self-referential loops on proprietary SDKs, internal protocols, and custom infrastructure—or silently reinvent utilities another team already hardened in production.
- **Data residency & privacy:** Proprietary source code cannot leave the company's network or hit public GitHub search.
- **Vector-DB RAG is operationally brittle:** Maintaining a centralized code embedding index causes stale results, heavy re-indexing pipelines, and **ACL/permission leak risks** across restricted internal repos.

### Clarification: GitHub Blackbird vs. Sourcegraph Zoekt

GitHub does **not** use Sourcegraph under the hood—the two ecosystems use different engines:

| Engine | Owner / Ecosystem | Language | Indexing Approach | Self-Hostable? |
| :--- | :--- | :--- | :--- | :---: |
| **Blackbird** | GitHub (GitHub.com & GHE) | Rust | Custom n-gram index + permissions compiled into query clauses | No (proprietary) |
| **Zoekt** | Sourcegraph (originally Google / Han-Wen Nienhuys) | Go | Trigram indexing + Ctags symbol data | **Yes (Apache 2.0 open source)** |

This distinction actually **strengthens** the enterprise option:
- **If the company already uses Sourcegraph:** `lab-1` plugs directly into their existing Sourcegraph Search API—inheriting multi-host repo syncing (GitHub Enterprise, GitLab, Bitbucket, Perforce), fast search with **no 10 req/min public GitHub limit**, and native per-user RBAC/permissions.
- **If the company does *not* pay for Sourcegraph:** `lab-1` could still run privately paired with open-source **Zoekt** (or GitHub Enterprise's internal API) as a self-contained on-prem stack.

### Why the `lab-1` Implementation Swap Is Minimal

Because [`pipeline.py`](../../backend/src/snippet_search/pipeline.py) and [`results.py`](../../backend/src/snippet_search/results.py) already separate planning (`prepare_search`), unified hit ingestion (`MergedFile`), and local ranking (`rank_candidates`):

| Pipeline Stage | Current (`lab-1` Public) | Enterprise (Sourcegraph / Zoekt) | Adaptation Effort |
| :--- | :--- | :--- | :---: |
| **1–2. Tags & Query Plan** | `ast_grep_tags.py` + `tag_selection.py` (`prepare_search()`) | Same AST tiers; serialize query syntax to Sourcegraph (`lang:python`, optional `repo:` filters). | **Trivial** |
| **3. Candidate Retrieval** | `github.py` (`search/code`, 10/min) + `without_private` | Swap in a `SourcegraphClient` using the caller's scoped token/ACL. Drop `without_private` (Sourcegraph enforces visibility). | **Small adapter** |
| **4. File Ingestion** | `MergedFile` + `RawFetcher` | `MergedFile` already supports inline `code: str \| None`; populate directly from Sourcegraph search/blob responses. | **Already supported** |
| **5. AST Isolation & Ranking** | `ast_subtrees.py` + local `microsoft/unixcoder-base` (`rank_candidates()`) | Runs **100% inside the customer's VPC** with **zero vector store**. | **Unchanged** |
| **6. LLM Tagging / Explanation** | Optional Gemini API | Handled by the customer's own coding agent (MCP client) or internal LLM gateway—zero external egress. | **Optional / Zero egress** |

**Strongest architectural differentiator ("No Vector Store"):**
As documented in [`CLAUDE.md`](../../CLAUDE.md), `lab-1` embeds only the top ~50 isolated AST subtrees *on demand* and discards them. Paired with Sourcegraph's live, permission-scoped trigram search, an enterprise gets **semantic/functional code matching with zero embedding index to sync, zero staleness, and automatic enforcement of live repo ACLs**.

### Enterprise Product Surfaces
1. **Internal Coding-Agent MCP (Track A, Private):** Stops Claude Code / Cursor / Copilot from reinventing internal auth, retry, telemetry, or ETL patterns.
2. **Golden-Repo PR Audit Bot (Track B, Private):** Runs CI audits scoped to vetted internal repos (e.g., `repo:^org/(core|platform|shared)-.*`) to flag hand-rolled duplicates and architectural drift before merge.

### Risks & Open Questions to Validate
1. **Multi-language coverage:** `ast_grep_tags.py` currently parses Python only (`ast`). Enterprise codebases are typically polyglot (TypeScript, Go, Java, C#); moving tag extraction to **tree-sitter** (already used in `ast_subtrees.py`) and leveraging UniXcoder's multi-language pretraining would be the main engineering lift.
2. **Separating "field-tested" from "legacy":** Private repos contain plenty of deprecated code alongside golden patterns. Functional similarity alone does not guarantee quality—Sourcegraph's `repo:` filters, path allowlists, or recency/ownership weighting are essential to target *vetted* code.
3. **Positioning alongside Sourcegraph's own AI tools:** Sourcegraph already ships Cody and a Sourcegraph MCP for keyword/natural-language search. `lab-1`'s distinct wedge is **snippet-to-snippet functional equivalence** (AST subtree isolation + embedding cosine ranking)—finding *different text, same behavior* where keyword search falls short.
