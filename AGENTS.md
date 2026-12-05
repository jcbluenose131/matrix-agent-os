# AGENTS.md — Agent Engineering Conventions for `matrix-agent-os`

This repository is designed for multi-agent coding harnesses (**Grok Build**, Antigravity, OpenCode) sharing a common local-first MCP backbone.

## Architecture Invariants
1. **Zero-VRAM Memory Isolation (`openmymemo-mcp`)**:
   - Lexical CJK bigram matching, SQLite vector cache, and CPU INT8 reranking MUST consume `0 MiB VRAM`.
   - When updating an existing architectural decision or task state, always supply a deterministic `dedupe_key` or call `openmymemo_supersede` instead of stacking duplicate drafts.
2. **Tri-Protocol Gateway Security (`strata-gateway`)**:
   - Never log raw `Authorization` headers, `x-api-key` values, `XAI_API_KEY`, or prompt payloads in `gateway_audit.jsonl`.
   - All image inputs must pass strict inline base64 validation (`sanitizer.py`); remote HTTP(S) URLs and local file paths are blocked to eliminate SSRF/LFI vectors.
   - Local GPU thermal/power cutoffs automatically trigger safe unload or xAI Grok overflow routing when configured.
3. **Privacy-First Vertical Agents (`legaltech-mcp`, `chief-of-staff`)**:
   - Outbound cloud prompts for sensitive legal facts must pass `legal_mask_pii` + `legal_audit_egress` before transmission.
   - Deadline scanning (`DeadlineRadar`) and chronopharmacology interaction checks (`ClinicalConflictEngine`) run deterministically at `0 LLM tokens`.

## Verification Commands
```bash
pytest -q
ruff check packages tests
```
