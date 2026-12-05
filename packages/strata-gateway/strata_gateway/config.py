"""Declarative configuration loader for strata-gateway."""
from __future__ import annotations

import dataclasses
import ipaddress
import json
import os
from pathlib import Path
from typing import Any

MODULE_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = MODULE_ROOT / "config" / "gateway.json"
DEFAULT_DATA_DIR = MODULE_ROOT / "data"
DEFAULT_KEYS_PATH = DEFAULT_DATA_DIR / "keys.json"
DEFAULT_AUDIT_LOG = DEFAULT_DATA_DIR / "gateway_audit.jsonl"
DEFAULT_RUNTIME_LOG = DEFAULT_DATA_DIR / "gateway.log"
_WSL_USER = os.environ.get("MATRIX_WSL_USER", "user")
OPENCLAW_CONFIG_WIN = Path(rf"\\wsl.localhost\Ubuntu\home\{_WSL_USER}\.openclaw\openclaw.json")
OPENCLAW_CONFIG_WSL = Path.home() / ".openclaw" / "openclaw.json"


def resolve_openclaw_config() -> Path:
    if os.name == "nt":
        return OPENCLAW_CONFIG_WIN
    return OPENCLAW_CONFIG_WSL


@dataclasses.dataclass(frozen=True)
class GatewayConfig:
    version: str = "1.0.0"
    bind_host: str = "0.0.0.0"
    port: int = 18900
    allowed_source_cidrs: tuple[str, ...] = (
        "127.0.0.1/32",
    )
    strata_url: str = "http://127.0.0.1:8099"
    arbiter_host: str = "127.0.0.1"
    arbiter_port: int = 18899
    vision_status_url: str = "http://127.0.0.1:1810/api/status"
    openclaw_gateway_port: int = 18789
    reranker_port: int = 18898
    idle_release_s: float = 600.0
    reconcile_interval_s: float = 15.0
    load_timeout_s: float = 210.0
    unload_timeout_s: float = 45.0
    drain_timeout_s: float = 45.0
    max_queue_size: int = 4
    max_body_bytes: int = 33_554_432
    max_images_per_request: int = 8
    max_image_bytes: int = 20_971_520
    min_avail_commit_gb: float = 76.0
    shed_cpu_plane_phys_gb: float = 58.0
    shed_cpu_plane_commit_gb: float = 86.0
    min_gpu0_free_mib: int = 10500
    min_gpu1_free_mib: int = 8500
    reclaimed_vram_max_mib: int = 600
    thermal_soft_gpu0_c: float = 78.0
    thermal_soft_gpu1_c: float = 74.0
    thermal_soft_pause_s: float = 10.0
    thermal_hard_gpu0_c: float = 83.0
    thermal_hard_gpu1_c: float = 79.0
    thermal_resume_gpu0_c: float = 70.0
    thermal_resume_gpu1_c: float = 65.0
    power_hard_total_w: float = 395.0
    power_hard_sustain_s: float = 5.0
    auth_fail_max_per_min: int = 10
    auth_ban_seconds: int = 300
    pure_models: tuple[str, ...] = ("strata/qwen-pure", "qwen-pure", "qwen3.8-flash-next")
    uncensored_models: tuple[str, ...] = ("strata/qwen-uncensored", "qwen-uncensored")

    def parsed_networks(self) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        nets = []
        for cidr in self.allowed_source_cidrs:
            try:
                nets.append(ipaddress.ip_network(cidr, strict=False))
            except ValueError:
                continue
        return tuple(nets)

    def ip_allowed(self, ip_str: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip_str)
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
                addr = addr.ipv4_mapped
        except ValueError:
            return False
        if addr.is_loopback:
            return True
        return any(addr in net for net in self.parsed_networks())

    def all_models(self) -> tuple[str, ...]:
        return self.pure_models + self.uncensored_models


def load_config(path: Path | None = None) -> GatewayConfig:
    cfg_path = path or Path(os.environ.get("STRATA_GATEWAY_CONFIG", str(DEFAULT_CONFIG_PATH)))
    raw: dict[str, Any] = {}
    if cfg_path.is_file():
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))

    models_blk = raw.get("models") or {}
    pure_models = tuple(models_blk.get("pure") or ("strata/qwen-pure", "qwen-pure", "qwen3.8-flash-next"))
    uncensored_models = tuple(models_blk.get("uncensored") or ("strata/qwen-uncensored", "qwen-uncensored"))

    return GatewayConfig(
        version=str(raw.get("version", "1.0.0")),
        bind_host=os.environ.get("STRATA_GATEWAY_HOST", str(raw.get("bind_host", "0.0.0.0"))),
        port=int(os.environ.get("STRATA_GATEWAY_PORT", raw.get("port", 18900))),
        allowed_source_cidrs=tuple(raw.get("allowed_source_cidrs") or (
            "127.0.0.1/32",
        )),
        strata_url=os.environ.get("STRATA_URL", str(raw.get("strata_url", "http://127.0.0.1:8099"))).rstrip("/"),
        arbiter_host=os.environ.get("VRAM_ARBITER_HOST", str(raw.get("arbiter_host", "127.0.0.1"))),
        arbiter_port=int(os.environ.get("VRAM_ARBITER_PORT", raw.get("arbiter_port", 18899))),
        vision_status_url=str(raw.get("vision_status_url", "http://127.0.0.1:1810/api/status")),
        openclaw_gateway_port=int(raw.get("openclaw_gateway_port", 18789)),
        reranker_port=int(raw.get("reranker_port", 18898)),
        idle_release_s=float(raw.get("idle_release_s", 600.0)),
        reconcile_interval_s=float(raw.get("reconcile_interval_s", 15.0)),
        load_timeout_s=float(raw.get("load_timeout_s", 210.0)),
        unload_timeout_s=float(raw.get("unload_timeout_s", 45.0)),
        drain_timeout_s=float(raw.get("drain_timeout_s", 45.0)),
        max_queue_size=int(raw.get("max_queue_size", 4)),
        max_body_bytes=int(raw.get("max_body_bytes", 33_554_432)),
        max_images_per_request=int(raw.get("max_images_per_request", 8)),
        max_image_bytes=int(raw.get("max_image_bytes", 20_971_520)),
        min_avail_commit_gb=float(raw.get("min_avail_commit_gb", 76.0)),
        shed_cpu_plane_phys_gb=float(raw.get("shed_cpu_plane_phys_gb", 58.0)),
        shed_cpu_plane_commit_gb=float(raw.get("shed_cpu_plane_commit_gb", 86.0)),
        min_gpu0_free_mib=int(raw.get("min_gpu0_free_mib", 10500)),
        min_gpu1_free_mib=int(raw.get("min_gpu1_free_mib", 8500)),
        reclaimed_vram_max_mib=int(raw.get("reclaimed_vram_max_mib", 600)),
        thermal_soft_gpu0_c=float(raw.get("thermal_soft_gpu0_c", 78.0)),
        thermal_soft_gpu1_c=float(raw.get("thermal_soft_gpu1_c", 74.0)),
        thermal_soft_pause_s=float(raw.get("thermal_soft_pause_s", 10.0)),
        thermal_hard_gpu0_c=float(raw.get("thermal_hard_gpu0_c", 83.0)),
        thermal_hard_gpu1_c=float(raw.get("thermal_hard_gpu1_c", 79.0)),
        thermal_resume_gpu0_c=float(raw.get("thermal_resume_gpu0_c", 70.0)),
        thermal_resume_gpu1_c=float(raw.get("thermal_resume_gpu1_c", 65.0)),
        power_hard_total_w=float(raw.get("power_hard_total_w", 395.0)),
        power_hard_sustain_s=float(raw.get("power_hard_sustain_s", 5.0)),
        auth_fail_max_per_min=int(raw.get("auth_fail_max_per_min", 10)),
        auth_ban_seconds=int(raw.get("auth_ban_seconds", 300)),
        pure_models=pure_models,
        uncensored_models=uncensored_models,
    )
