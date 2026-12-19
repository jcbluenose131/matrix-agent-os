"""Tests for LegalTech MCP server: PII egress gate, statute verifier, conflict resolver & fees."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from legaltech_mcp.deid import deid_manager
from legaltech_mcp.mcp_server import handle_rpc_request


def test_pii_redaction_egress_audit_and_restoration() -> None:
    raw = "當事人張大明（身分證 A123456789，手機 0912-345-678，信箱 demo@example.com）匯款至 12345678901234。"
    safe_before, viols_before = deid_manager.audit_egress(raw)
    assert safe_before is False
    assert len(viols_before) >= 3

    masked, mapping = deid_manager.mask(raw, parties={"張大明": "[當事人A]"})
    assert "A123456789" not in masked
    assert "0912-345-678" not in masked
    assert "demo@example.com" not in masked

    safe_after, viols_after = deid_manager.audit_egress(masked)
    assert safe_after is True
    assert viols_after == []

    restored = deid_manager.unmask(masked, mapping)
    assert restored == raw


def test_mcp_jsonrpc_handshake_and_tools(tmp_path: Path) -> None:
    init_resp = handle_rpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "legaltech-mcp"

    list_resp = handle_rpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert list_resp is not None
    tools = list_resp["result"]["tools"]
    names = {t["name"] for t in tools}
    expected_tools = {
        "legal_mask_pii",
        "legal_audit_egress",
        "legal_resolve_conflict",
        "legal_check_limitations",
        "legal_verify_statute",
        "legal_calc_court_fee",
    }
    assert expected_tools == names
    for tool in tools:
        ann = tool["annotations"]
        for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert isinstance(ann[hint], bool)
        assert ann["readOnlyHint"] is True
        assert ann["destructiveHint"] is False
        assert ann["idempotentHint"] is True
        assert ann["openWorldHint"] is False

    # PII redaction & egress audit via MCP tools/call
    mask_resp = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {
                "name": "legal_mask_pii",
                "arguments": {"text": "Contact demo@example.com or 0912-345-678."},
            },
        }
    )
    masked_text = json.loads(mask_resp["result"]["content"][0]["text"])["masked_text"]
    audit_resp = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 22,
            "method": "tools/call",
            "params": {"name": "legal_audit_egress", "arguments": {"text": masked_text}},
        }
    )
    assert json.loads(audit_resp["result"]["content"][0]["text"])["is_safe"] is True

    # Statutory limitations radar via MCP tools/call
    lim_resp = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 23,
            "method": "tools/call",
            "params": {
                "name": "legal_check_limitations",
                "arguments": {
                    "category": "contract",
                    "start_date": "2020-01-01",
                    "reference_date": "2026-12-19",
                },
            },
        }
    )
    lim_data = json.loads(lim_resp["result"]["content"][0]["text"])
    assert lim_resp["result"]["isError"] is False
    assert isinstance(lim_data, dict)

    # Conflict precedence: Patent Act (special statute) must outrank Civil Code (general statute)
    conf_resp = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "legal_resolve_conflict",
                "arguments": {
                    "involved_laws": ["民法", "專利法", "智慧財產案件審理法"],
                    "domain": "專利",
                    "case_facts": "境外企業在台灣境內實施專利侵權",
                },
            },
        }
    )
    payload = json.loads(conf_resp["result"]["content"][0]["text"])
    assert payload["precedence_order"][0]["law_name"] == "專利法"
    assert payload["concurrence"]["is_cross_border"] is True

    # Anti-hallucination statute check against synthetic SQLite corpus
    db = tmp_path / "statutes.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE articles (law_name TEXT, article_no TEXT, content TEXT)")
    conn.execute("INSERT INTO articles VALUES ('專利法', '第 96 條', '發明專利權人對於侵害其專利權者，得請求除去之。')")
    conn.commit()
    conn.close()

    ok_stat = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "legal_verify_statute",
                "arguments": {"law_name": "專利法", "article_no": "96", "db_path": str(db)},
            },
        }
    )
    assert json.loads(ok_stat["result"]["content"][0]["text"])["exists"] is True

    fake_stat = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "legal_verify_statute",
                "arguments": {"law_name": "專利法", "article_no": "9999", "db_path": str(db)},
            },
        }
    )
    assert json.loads(fake_stat["result"]["content"][0]["text"])["exists"] is False

    # Court fee ladder check
    fee_resp = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "legal_calc_court_fee", "arguments": {"claim_amount": 1_500_000}},
        }
    )
    fee_data = json.loads(fee_resp["result"]["content"][0]["text"])
    assert fee_data["procedure_type"] == "ordinary"
    assert fee_data["first_instance_fee"] == 14_500
