"""Zero-dependency JSON-RPC 2.0 MCP stdio server for LegalTech Safety & Normative Reasoning.

Exposes 6 deterministic legal engineering tools compatible with Grok Build CLI, Antigravity,
OpenCode, and any standard Model Context Protocol (MCP) host:
  - legal_mask_pii: Reversible PII redaction (National ID, phone, email, bank account, parties)
  - legal_audit_egress: Pre-cloud-LLM safety gate blocking unmasked personal data
  - legal_resolve_conflict: 7-tier statutory precedence & cross-codal concurrence analysis
  - legal_check_limitations: Statutory limitations & preclusion deadline radar
  - legal_verify_statute: Anti-hallucination statute citation verifier against SQLite corpus
  - legal_calc_court_fee: Progressive civil litigation fee & procedural track calculator
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from legaltech_mcp.conflict_resolver import conflict_resolver
from legaltech_mcp.deid import deid_manager
from legaltech_mcp.fees import calculate_civil_court_fee
from legaltech_mcp.limitations_radar import LimitationsRadar
from legaltech_mcp.verifier import CitationVerifier

TOOLS: list[dict[str, Any]] = [
    {
        "name": "legal_mask_pii",
        "description": "Reversibly redact personal identifiable information (IDs, phones, emails, bank accounts, party names) before sending legal facts to a cloud LLM.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "parties": {"type": "object", "additionalProperties": {"type": "string"}},
            },
            "required": ["text"],
        },
    },
    {
        "name": "legal_audit_egress",
        "description": "Audit outbound prompt text to guarantee zero unmasked PII leaks to external cloud LLMs.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "legal_resolve_conflict",
        "description": "Resolve 7-tier statutory hierarchy precedence and cross-codal concurrence (patent/trade secret/labor/cross-border).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "involved_laws": {"type": "array", "items": {"type": "string"}},
                "domain": {"type": "string"},
                "case_facts": {"type": "string"},
            },
            "required": ["involved_laws"],
        },
    },
    {
        "name": "legal_check_limitations",
        "description": "Compute statutory limitations and preclusion countdowns with interruption protocols.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string"},
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "reference_date": {"type": "string", "description": "Optional YYYY-MM-DD"},
            },
            "required": ["category", "start_date"],
        },
    },
    {
        "name": "legal_verify_statute",
        "description": "Verify whether a cited statute and article exist in the local SQLite legal corpus to prevent LLM citation hallucinations.",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "law_name": {"type": "string"},
                "article_no": {"type": "string"},
                "db_path": {"type": "string"},
            },
            "required": ["law_name", "article_no"],
        },
    },
    {
        "name": "legal_calc_court_fee",
        "description": "Calculate progressive civil litigation court fees and procedural track (small_claim / summary / ordinary).",
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "claim_amount": {"type": "number"},
                "instance": {"type": "integer", "default": 1},
            },
            "required": ["claim_amount"],
        },
    },
]


def dispatch_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "legal_mask_pii":
        masked, mapping = deid_manager.mask(str(args.get("text") or ""), parties=args.get("parties"))
        return {"masked_text": masked, "mapping": mapping, "redacted_count": len(mapping)}

    if name == "legal_audit_egress":
        is_safe, violations = deid_manager.audit_egress(str(args.get("text") or ""))
        return {"is_safe": is_safe, "violations": violations}

    if name == "legal_resolve_conflict":
        laws = list(args.get("involved_laws") or [])
        precedence = conflict_resolver.resolve_precedence(laws)
        out: dict[str, Any] = {"precedence_order": precedence}
        if args.get("domain") or args.get("case_facts"):
            out["concurrence"] = conflict_resolver.analyze_cross_domain_concurrence(
                str(args.get("domain") or ""),
                str(args.get("case_facts") or ""),
            )
        return out

    if name == "legal_check_limitations":
        radar = LimitationsRadar()
        return radar.check_limitations(
            category=str(args.get("category") or "contract"),
            start_date_str=str(args.get("start_date") or ""),
            reference_date_str=args.get("reference_date"),
        )

    if name == "legal_verify_statute":
        db_p = Path(args["db_path"]) if args.get("db_path") else None
        verifier = CitationVerifier(statute_db_path=db_p)
        exists, content = verifier.verify_statute_article(
            str(args.get("law_name") or ""),
            str(args.get("article_no") or ""),
        )
        return {"exists": exists, "content": content}

    if name == "legal_calc_court_fee":
        return calculate_civil_court_fee(
            float(args.get("claim_amount") or 0),
            instance=int(args.get("instance") or 1),
        )

    raise ValueError(f"Unknown LegalTech MCP tool: {name}")


def handle_rpc_request(req: dict[str, Any]) -> dict[str, Any] | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "legaltech-mcp", "version": "1.0.0"},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            res = dispatch_tool(str(params.get("name") or ""), dict(params.get("arguments") or {}))
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_rpc_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
