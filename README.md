# Matrix Agent OS

[![CI](https://github.com/jcbluenose131/matrix-agent-os/actions/workflows/ci.yml/badge.svg)](https://github.com/jcbluenose131/matrix-agent-os/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![MCP Compatible](https://img.shields.io/badge/MCP-2024--11--05-green.svg)](https://modelcontextprotocol.io)
[![M8ven Score](https://m8ven.ai/badge/mcp/jcbluenose131-matrix-agent-os-k8uepv?v=3baf9631d0f526f8ca5aba64ddc992f3)](https://m8ven.ai/mcp/jcbluenose131-matrix-agent-os-k8uepv?s=readme)

> **Local-first multi-agent operating system infrastructure & production vertical agents** — enabling heterogeneous coding agents (**Grok Build**, Antigravity, OpenCode) to share 0-VRAM hybrid memory, a tri-protocol local/xAI inference gateway, per-device GPU locks, and privacy-hardened legal & chief-of-staff workflows.

**Live Companion Showcase (Research Pipeline in Active Tuning)**: [Institutional Quantitative Decision Models Showcase](https://jcbluenose131.github.io/institutional-decision-models/) — interactive multi-agent equity/macro/FX sample reports, flagship equations (CATDI, Net Gamma PDE, Mark-to-Swap Credit Pricing, Asset Ontology Router), and out-of-sample cohort calibration log. Live parameters and formulas are still being tuned before cleanup and release.

---

## Why This Exists (and Why I'm Migrating to Grok Build + Ultra)

Over the past year, I built a **30-module personal AI operating system (`Matrix`)** spanning quantitative macro/equity research, legal tech, chronopharmacology safety, and cross-agent engineering orchestration—powered by a hybrid of cloud coding agents and a local dual-GPU 125B MoE workstation (`22 GB` headless VRAM, `206.5K`-token KV cache tested at `52.4 tok/s`).

Running multi-agent synthesis at this scale exposed three hard production walls:
1. **Cross-agent amnesia**: Switching between terminal agents, IDE agents, and autonomous background daemons loses architectural decisions and repeats stale bugs.
2. **GPU contention & thermal/VRAM ceilings**: Local 125B MoE inference, vision pipelines, and multimodal tasks deadlock on VRAM or trip 390W dual-GPU thermal ceilings during 200K+ context synthesis.
3. **Privacy vs. frontier reasoning tension**: Sensitive legal facts and personal health schedules cannot leave localhost unmasked, yet complex multi-file refactors and 27-analyst synthesis hit rate limits and output-token truncation on existing cloud tiers.

This repository open-sources the **production infrastructure and privacy-safe vertical agents** extracted from that 30-module system, pre-wired with **Day-1 Ready Grok Build MCP configs** and an **`xai` upstream overflow adapter** so I can migrate my heavy multi-agent engineering and long-context synthesis workflows onto **Grok Build + Grok API** on Day 1.

---

## System Architecture

```mermaid
flowchart TB
  subgraph Harnesses["Multi-Agent Coding & Runtime Harnesses"]
    GB["Grok Build CLI / TUI<br/>(Day-1 Ready MCP + config.toml)"]
    IDE["IDE Agents<br/>(Antigravity / OpenCode)"]
    DAEMON["Background Autonomous Daemons"]
  end

  subgraph Core["Open-Source Core Infrastructure (matrix-agent-os)"]
    MEM["openmymemo-mcp<br/>0-VRAM Hybrid RAG MCP<br/>(CJK Bigram + CPU Vec + INT8 Rerank)"]
    GW["strata-gateway<br/>Tri-Protocol Proxy (OpenAI/Anthropic/Responses)<br/>SSRF Blocker + Thermal Cutoff + xAI Overflow"]
    GPU["vram-arbiter<br/>Per-Device GPU Mutex<br/>(gpu0 / gpu1 / all + TCP Keep-Alive)"]
  end

  subgraph Verticals["Production Vertical Agents"]
    LEG["legaltech-mcp<br/>PII Egress Gate + 47,744-Statute Verifier<br/>+ 7-Tier Normative Conflict Resolver"]
    COS["chief-of-staff<br/>0-Token Deadline Radar + 4-Gate Filter<br/>x Clinical Chronopharmacology Engine"]
    FIN["08_finance (Active Tuning)<br/>27 Analysts x 27 Radars x 19 Theories<br/>-> Live Public Showcase on GitHub Pages"]
  end

  subgraph Upstreams["Inference Backends"]
    LOCAL["Local Dual-GPU 125B MoE<br/>(Strata :8099, 22GB VRAM)"]
    XAI["xAI Grok API<br/>(api.x.ai/v1 overflow & primary)"]
  end

  Harnesses --> MEM
  Harnesses --> GW
  Harnesses --> LEG
  GW --> GPU
  GW --> LOCAL
  GW -->|"Explicit grok-* / >160K ctx / Thermal trip"| XAI
  COS --> MEM
  FIN -.->|"Sanitized HTML Reports & Benchmarks"| Harnesses
```

---

## Packages Included (Zero External Runtime Dependencies)

| Package | Path | What It Solves | Verified Engineering Details |
|---|---|---|---|
| **OpenMyMemo MCP** | `packages/openmymemo-mcp` | Cross-agent shared memory without stealing GPU VRAM | 4 MCP stdio tools (`briefing`, `remember`, `recall`, `supersede`), CJK bigram + CPU vector + INT8 reranker (`0 MiB VRAM`), `dedupe_key` atomic overwrite, 15-min anti-wear coarse mirror sync |
| **Strata Gateway (+ xAI Adapter)** | `packages/strata-gateway` | Unified tri-protocol proxy + hybrid local/Grok overflow routing | OpenAI `/v1/chat/completions`, Anthropic `/v1/messages`, `/v1/responses`; salted SHA-256 RBAC + IP brute-force ban; base64-only SSRF/LFI image sanitizer; **Day-1 Ready `xai_upstream.py`** with Anthropic→OpenAI translation and thermal/context overflow |
| **VRAM Arbiter v2** | `packages/vram-arbiter` | Eliminates GPU OOM deadlocks across concurrent agents | Per-device (`gpu0`/`gpu1`/`all`) mutex, TCP Keep-Alive millisecond crash reclaim, non-waking `/v1/status` probe, embedding model exemption |
| **LegalTech MCP** | `packages/legaltech-mcp` | Prevents legal PII leaks and LLM statute citation hallucinations | 6 JSON-RPC MCP tools: reversible PII masker + egress audit gate, SQLite statute citation verifier, 7-tier statutory precedence & cross-border conflict resolver, statutory limitations radar, civil court fee calculator |
| **Chief-of-Staff × Clinical** | `packages/chief-of-staff` | Zero-token cross-domain hydration without notification fatigue | Timeline-anchored lifecycle state machine (`>90d` dormancy), 4-Gate Editorial Filter (freshness, anti-nag, taboo, interruption value > cost), **zero-knowledge filename-only encrypted vault (`.kdbx`) conflict watchdog**, and deterministic FDA/AHA drug-supplement chronopharmacology engine with **fail-closed Zero-Blind-Intake label provenance gating** (defeating LLM web-summary laundering) & **undisclosed-dosage UL safety audit** (100% synthetic demo data) |

---

## Quickstart & Verification

```bash
git clone https://github.com/jcbluenose131/matrix-agent-os.git
cd matrix-agent-os

# Run the entire 5-package unit & integration test suite (Python 3.11+, stdlib only)
pip install pytest ruff
pytest -v
ruff check packages tests
```

## Using with Grok Build (Day-1 Ready)

Ready-to-drop configuration templates live in [`examples/grok-build/`](examples/grok-build/):

1. Copy [`examples/grok-build/config.toml`](examples/grok-build/config.toml) to `~/.grok/config.toml` to route Grok Build through `strata-gateway` (hybrid local MoE + `xai/grok-4` overflow).
2. Mount `openmymemo-mcp` and `legaltech-mcp` using [`examples/grok-build/mcp_servers.json`](examples/grok-build/mcp_servers.json):

```bash
# Test OpenMyMemo MCP stdio server directly
PYTHONPATH=packages/openmymemo-mcp python -m openmymemo_mcp --mcp-stdio

# Test LegalTech MCP stdio server directly
PYTHONPATH=packages/legaltech-mcp python -m legaltech_mcp.mcp_server
```

---

## Production Hardware & Calibration Context

- **Local Workstation**: Dual headless GPUs (`RTX 5070 12GB` + `RTX 3080 10GB` = `22 GB` pure compute VRAM, `390W` thermal ceiling, `128 GB` RAM) — `206,513`-token cold prefill at `199.7 tok/s`, decode at `40.9 tok/s`, prefix-reuse at `52.4 tok/s`.
- **Quantitative Research Module (`08_finance`)**: Live parameters, thresholds, and full mathematical formulations are still being actively tuned and iterated on; once finalized and cleaned up, they will be published separately. In the meantime, inspect live HTML sample reports, core equations, and the cohort calibration log on the **[Public Quant Showcase](https://jcbluenose131.github.io/institutional-decision-models/)**.

## License

MIT License — see [LICENSE](LICENSE). Security & privacy boundaries documented in [SECURITY.md](SECURITY.md).
