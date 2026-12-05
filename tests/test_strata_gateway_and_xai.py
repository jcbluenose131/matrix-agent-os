"""Tests for Strata Tri-Protocol Gateway security controls and Day-1 xAI Grok upstream routing."""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Any

import pytest

from strata_gateway.auth import KeyStore
from strata_gateway.config import GatewayConfig
from strata_gateway.sanitizer import ImageSanitizationError, sanitize_request_payload
from strata_gateway.server import FairInferenceQueue
from strata_gateway.xai_upstream import (
    HybridRouter,
    XaiUpstreamClient,
    XaiUpstreamConfig,
    translate_anthropic_to_openai_chat,
)


def test_keystore_salted_auth_and_bruteforce_ban(tmp_path: Path) -> None:
    cfg = GatewayConfig(auth_fail_max_per_min=3, auth_ban_seconds=60)
    ks = KeyStore(keys_path=tmp_path / "keys.json", cfg=cfg)
    kid, token = ks.create_key("standard", "grok-build-client")

    principal, reason = ks.authenticate(token, "127.0.0.1")
    assert reason == "ok"
    assert principal is not None
    assert principal.key_id == kid
    assert not principal.is_admin

    # Trigger brute-force lockout on another IP
    for _ in range(3):
        p, r = ks.authenticate("sk-invalid", "192.0.2.99")
        assert p is None
        assert r == "invalid_api_key"
    p_ban, r_ban = ks.authenticate(token, "192.0.2.99")
    assert p_ban is None
    assert r_ban.startswith("rate_limited:")


def test_image_sanitizer_blocks_ssrf_and_lfi_allows_base64() -> None:
    tiny_png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode("ascii")
    ok_payload = {
        "messages": [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{tiny_png}"}}]}
        ]
    }
    stats = sanitize_request_payload(ok_payload)
    assert stats["images_checked"] == 1

    # Block SSRF remote URL
    with pytest.raises(ImageSanitizationError) as exc_ssrf:
        sanitize_request_payload(
            {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "http://169.254.169.254/latest/meta-data/"}}]}]}
        )
    assert exc_ssrf.value.code == "disallowed_image_url_ssrf"

    # Block LFI local path
    with pytest.raises(ImageSanitizationError) as exc_lfi:
        sanitize_request_payload(
            {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "/etc/passwd"}}]}]}
        )
    assert exc_lfi.value.code == "disallowed_image_source"


def test_fair_inference_queue_admission_cap() -> None:
    q = FairInferenceQueue(max_queue_size=1)
    ok, pos = q.acquire(timeout_s=1.0)
    assert ok and pos == 0
    assert q.stats()["busy"] == 1
    q.release()
    assert q.stats()["busy"] == 0


def test_hybrid_router_local_vs_xai_overflow() -> None:
    router = HybridRouter(
        XaiUpstreamConfig(
            enabled=True,
            default_model="grok-4",
            overflow_context_tokens=100,
        )
    )
    # 1. Explicit grok-* model prefix always routes to xAI
    d1 = router.select_route({"model": "xai/grok-4", "messages": [{"role": "user", "content": "hi"}]})
    assert d1.target == "xai"
    assert d1.model == "grok-4"
    assert d1.reason == "explicit_xai_model_prefix"

    # 2. Small local request stays on local dual-GPU Strata
    d2 = router.select_route({"model": "strata/qwen-pure", "messages": [{"role": "user", "content": "hi"}]})
    assert d2.target == "local"

    # 3. Context overflow spills automatically to Grok
    big_text = "quant-analysis " * 80
    d3 = router.select_route({"model": "strata/qwen-pure", "messages": [{"role": "user", "content": big_text}]})
    assert d3.target == "xai"
    assert d3.reason == "context_window_overflow"

    # 4. Thermal cutoff spills safely to Grok instead of 503
    d4 = router.select_route(
        {"model": "strata/qwen-pure", "messages": [{"role": "user", "content": "hi"}]},
        local_thermal_tripped=True,
    )
    assert d4.target == "xai"
    assert d4.reason == "local_thermal_cutoff_overflow"


def test_xai_upstream_client_mocked_anthropic_translation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XAI_API_KEY", "xai-test-mock-key")
    captured: dict[str, Any] = {}

    class _FakeResp(io.BytesIO):
        status = 200

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    def _fake_opener(req: Any, timeout: float = 10.0) -> _FakeResp:
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp(json.dumps({"id": "chatcmpl-mock", "choices": [{"message": {"content": "ok"}}]}).encode("utf-8"))

    client = XaiUpstreamClient(XaiUpstreamConfig(enabled=True), opener=_fake_opener)
    status, body = client.forward_json(
        "/v1/messages",
        {
            "model": "xai/grok-4",
            "system": "You are a systems architect.",
            "messages": [{"role": "user", "content": [{"type": "text", "text": "Audit this diff"}]}],
            "max_tokens": 2048,
        },
    )
    assert status == 200
    assert body["id"] == "chatcmpl-mock"
    assert captured["url"] == "https://api.x.ai/v1/chat/completions"
    assert captured["auth"] == "Bearer xai-test-mock-key"
    assert captured["body"]["model"] == "grok-4"
    assert captured["body"]["messages"][0]["role"] == "system"

    translated = translate_anthropic_to_openai_chat({"messages": [{"role": "user", "content": "hello"}]}, "grok-4")
    assert translated["model"] == "grok-4"
