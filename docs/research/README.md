# Research

The design sources behind the pipeline. `CLAUDE.md` lists the files; this page describes the PDFs and keeps ideas nobody has investigated yet.

## Reference PDFs

- `Vector-Embeding.pdf` — the full end-to-end embedding architecture (12 pp).
- `Resumen-Vector-Embeding.pdf` — cosine-similarity math and the pipeline map.
- `Resumen- Protocolo-AST.pdf` — AST definition, node structure, and the O(N)/O(M) complexity bounds.

## Agent integration & enterprise notes

- [`coding-agent-workflow-mcp.md`](coding-agent-workflow-mcp.md) — research note on modern coding agent loops, breaking self-referential debugging/refactoring cycles, the two staged GitHub MCP integration tracks (in-loop MCP vs. async third-party audit instance), and the v3.0 expansion to private enterprise repos via Sourcegraph / Zoekt.
- [`especificacion-v2-v3.md`](especificacion-v2-v3.md) — especificación preliminar en español de `lab-1` v2.0 (MCP + auditoría de terceros sobre GitHub) y v3.0 (expansión empresarial sobre repos privados con Sourcegraph / Zoekt).

## Unexplored: other code hosts

Idea from the team, not investigated yet: [gitee.com/explore/all](https://gitee.com/explore/all) and [gitcode.com](https://gitcode.com) as additional corpora to search. Both are in Chinese — translate the page. Nothing in the pipeline targets them; GitHub is the only host with a ticket.
