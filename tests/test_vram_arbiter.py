"""Tests for VRAM Arbiter v2 per-device scheduling and embedding model exemption."""
from __future__ import annotations

from vram_arbiter.daemon import _is_embedding_or_light, _target_devices


def test_target_device_mapping() -> None:
    assert _target_devices("gpu0") == {"gpu0"}
    assert _target_devices("gpu1") == {"gpu1"}
    assert _target_devices("all") == {"gpu0", "gpu1"}
    assert _target_devices("") == {"gpu0", "gpu1"}


def test_embedding_and_lightweight_model_exemption() -> None:
    assert _is_embedding_or_light({"name": "qwen3-embedding:0.6b", "size_vram": 1_840_000_000}) is True
    assert _is_embedding_or_light({"name": "bge-m3-embed", "size_vram": 3_000_000_000}) is True
    assert _is_embedding_or_light({"name": "qwen3:32b", "size_vram": 19_500_000_000}) is False
