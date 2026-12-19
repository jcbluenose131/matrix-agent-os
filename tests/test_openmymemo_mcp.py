"""End-to-end tests for OpenMyMemo MCP (0-VRAM hybrid retrieval, dedupe, and coarse mirror sync)."""
from __future__ import annotations

from pathlib import Path

import pytest

from openmymemo_mcp.contracts import MirrorSyncReason
from openmymemo_mcp.syncer import (
    MatrixCoarseMirrorSyncer,
    _extract_query_tokens,
    _search_records,
    build_briefing,
)


def test_cjk_and_latin_tokenization() -> None:
    tokens = _extract_query_tokens("跨平台記憶 MCP 閘道")
    assert "mcp" in tokens
    assert "跨平" in tokens
    assert "記憶" in tokens
    assert "閘道" in tokens


def test_remember_dedupe_supersede_and_recall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENMYMEMO_DISABLE_SEMANTIC", "1")
    hot_dir = tmp_path / "hot"
    mirror_dir = tmp_path / "mirror"
    wsl_dir = tmp_path / "wsl_mirror"
    syncer = MatrixCoarseMirrorSyncer(hot_dir=hot_dir, mirror_dir=mirror_dir, wsl_dir=wsl_dir)

    r1, replaced1 = syncer.add_memory_with_receipt(
        content="Strata Gateway v1.0 supports OpenAI and Anthropic protocols on port 18900.",
        topic_group="architecture",
        source_platform="antigravity",
        module_tags=["strata-gateway"],
        dedupe_key="module:strata-gateway",
    )
    assert replaced1 == []

    # Same dedupe_key atomically updates in place instead of stacking duplicate drafts
    r2, replaced2 = syncer.add_memory_with_receipt(
        content="Strata Gateway v1.1 adds Day-1 Ready xAI Grok upstream routing and thermal overflow.",
        topic_group="architecture",
        source_platform="grok-build",
        module_tags=["strata-gateway", "xai"],
        dedupe_key="module:strata-gateway",
    )
    assert len(replaced2) == 1
    assert replaced2[0]["record_id"] == r1.record_id
    active_recs = [r for r in syncer.load_records() if r.trust_tier.value != "superseded"]
    assert len(active_recs) == 1

    hits = _search_records(syncer.load_records(), "xAI Grok thermal overflow", limit=3, vector_db_path=hot_dir / "vectors.sqlite")
    assert len(hits) >= 1
    assert hits[0].record_id == r2.record_id

    # Explicit supersede replaces outdated entry
    sup_res = syncer.supersede_memory(
        old_record_id=r2.record_id,
        new_content="Strata Gateway v1.2 adds Responses API + Grok overflow routing.",
        source_platform="grok-build",
    )
    assert sup_res["status"] == "superseded"
    assert sup_res["new_record"]["record_id"] != r2.record_id

    briefing = build_briefing(syncer, limit=5)
    assert "recent_memories" in briefing
    assert len(briefing["recent_memories"]) >= 1


def test_coarse_mirror_sync_coalesces_into_topic_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENMYMEMO_DISABLE_SEMANTIC", "1")
    hot_dir = tmp_path / "hot"
    mirror_dir = tmp_path / "mirror"
    wsl_dir = tmp_path / "wsl_mirror"
    syncer = MatrixCoarseMirrorSyncer(hot_dir=hot_dir, mirror_dir=mirror_dir, wsl_dir=wsl_dir)
    syncer.add_memory(
        content="Zero-VRAM invariant: embeddings and INT8 reranker stay strictly on CPU.",
        topic_group="decisions",
        source_platform="grok-build",
        dedupe_key="decision:zero-vram",
    )
    receipt = syncer.sync_if_eligible(reason=MirrorSyncReason.MANUAL_FORCE, force=True)
    assert receipt.debounce_blocked is False
    assert receipt.topic_files_written >= 1
    decisions_md = mirror_dir / "decisions.md"
    assert decisions_md.is_file()
    assert "Zero-VRAM invariant" in decisions_md.read_text(encoding="utf-8")


def test_mcp_stdio_tools_list_annotations_and_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify all 4 OpenMyMemo MCP tools expose explicit boolean annotations and work end-to-end."""
    import io
    import json
    import sys

    from openmymemo_mcp.syncer import run_mcp_stdio

    monkeypatch.setenv("OPENMYMEMO_DISABLE_SEMANTIC", "1")
    monkeypatch.setenv("OPENMYMEMO_DISABLE_BG_WORKER", "1")
    monkeypatch.setenv("OPENMYMEMO_PLATFORM", "antigravity")

    syncer = MatrixCoarseMirrorSyncer(
        hot_dir=tmp_path / "hot",
        mirror_dir=tmp_path / "mirror",
        wsl_dir=tmp_path / "wsl_mirror",
    )

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "openmymemo_remember",
                "arguments": {"content": "Annotation test record", "topic_group": "decisions"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "openmymemo_recall", "arguments": {"query": "Annotation test"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "openmymemo_briefing", "arguments": {"limit": 3}},
        },
    ]
    fake_stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    fake_stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdin", fake_stdin)
    monkeypatch.setattr(sys, "stdout", fake_stdout)
    assert run_mcp_stdio(syncer) == 0

    responses = [json.loads(line) for line in fake_stdout.getvalue().splitlines() if line.strip()]
    assert len(responses) == 4

    tools = responses[0]["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
    assert set(by_name) == {
        "openmymemo_briefing",
        "openmymemo_remember",
        "openmymemo_supersede",
        "openmymemo_recall",
    }
    for t in tools:
        ann = t["annotations"]
        for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert isinstance(ann[hint], bool)
    assert by_name["openmymemo_briefing"]["annotations"]["readOnlyHint"] is True
    assert by_name["openmymemo_recall"]["annotations"]["readOnlyHint"] is True
    assert by_name["openmymemo_remember"]["annotations"]["readOnlyHint"] is False
    assert by_name["openmymemo_remember"]["annotations"]["destructiveHint"] is False
    assert by_name["openmymemo_supersede"]["annotations"]["destructiveHint"] is True

    remembered = json.loads(responses[1]["result"]["content"][0]["text"])
    recalled = json.loads(responses[2]["result"]["content"][0]["text"])
    briefed = json.loads(responses[3]["result"]["content"][0]["text"])
    assert recalled[0]["record_id"] == remembered["record_id"]
    assert "recent_memories" in briefed

    # Explicitly exercise openmymemo_supersede via MCP stdio
    fake_stdin2 = io.StringIO(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "openmymemo_supersede",
                    "arguments": {
                        "old_record_id": remembered["record_id"],
                        "new_content": "Superseded annotation test record",
                    },
                },
            }
        )
        + "\n"
    )
    fake_stdout2 = io.StringIO()
    monkeypatch.setattr(sys, "stdin", fake_stdin2)
    monkeypatch.setattr(sys, "stdout", fake_stdout2)
    assert run_mcp_stdio(syncer) == 0
    sup_resp = json.loads(fake_stdout2.getvalue().splitlines()[0])
    sup_data = json.loads(sup_resp["result"]["content"][0]["text"])
    assert sup_data["status"] == "superseded"
