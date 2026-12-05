"""Day-1 Ready xAI / Grok Upstream Adapter & Hybrid Local-Cloud Routing Policy for Strata Gateway.

Enables seamless tri-protocol (OpenAI / Anthropic / Responses) routing between a local
dual-GPU MoE inference server (Strata) and xAI's Grok API (`https://api.x.ai/v1`) with:
  1. Model-prefix routing (`grok-*`, `xai/*` -> xAI upstream; `strata/*`, `qwen-*` -> local GPU).
  2. Automatic overflow fallback from local GPU -> Grok when:
     - Prompt token estimate exceeds local KV-cache threshold (`overflow_context_tokens`), OR
     - Local GPU thermal/power circuit breaker trips (`503 thermal_hard_cutoff`), OR
     - Local admission queue is saturated (`429 queue_full`).
  3. Zero-key-leakage audit metadata (never logs `XAI_API_KEY` or request prompts).
"""
from __future__ import annotations

import dataclasses
import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable


DEFAULT_XAI_BASE_URL = "https://api.x.ai/v1"
DEFAULT_XAI_MODEL = "grok-4"
XAI_MODEL_PREFIXES = ("grok-", "xai/")


@dataclasses.dataclass(frozen=True)
class XaiUpstreamConfig:
    """Declarative configuration for the xAI / Grok upstream target."""

    enabled: bool = False
    base_url: str = DEFAULT_XAI_BASE_URL
    api_key_env: str = "XAI_API_KEY"
    default_model: str = DEFAULT_XAI_MODEL
    timeout_s: float = 120.0
    overflow_context_tokens: int = 160_000
    fallback_on_thermal_cutoff: bool = True
    fallback_on_queue_full: bool = True

    def resolve_api_key(self) -> str:
        """Read xAI API key strictly from environment variable (never persisted in config)."""
        return os.environ.get(self.api_key_env, "").strip()

    def is_ready(self) -> bool:
        return bool(self.enabled and self.resolve_api_key())


@dataclasses.dataclass(frozen=True)
class RouteDecision:
    """Structured routing outcome returned by HybridRouter.select_route()."""

    target: str  # "local" | "xai"
    model: str
    reason: str
    estimated_tokens: int = 0


def normalize_xai_model_name(model: str, default_model: str = DEFAULT_XAI_MODEL) -> str:
    """Strip optional `xai/` provider prefix while preserving canonical Grok model IDs."""
    raw = (model or "").strip()
    if not raw:
        return default_model
    if raw.lower().startswith("xai/"):
        return raw.split("/", 1)[1].strip() or default_model
    return raw


def is_xai_model(model: str) -> bool:
    norm = (model or "").strip().lower()
    return any(norm.startswith(prefix) for prefix in XAI_MODEL_PREFIXES)


def estimate_payload_tokens(payload: dict[str, Any]) -> int:
    """Fast deterministic token upper-bound estimate (~3.5 chars/token across Latin + CJK)."""
    try:
        serialized = json.dumps(payload.get("messages") or payload.get("input") or "", ensure_ascii=False)
    except (TypeError, ValueError):
        serialized = ""
    return max(0, int(len(serialized) / 3.5))


class HybridRouter:
    """Routes incoming inference requests between local dual-GPU Strata and xAI Grok API."""

    def __init__(self, xai_cfg: XaiUpstreamConfig) -> None:
        self.xai_cfg = xai_cfg

    def select_route(
        self,
        payload: dict[str, Any],
        *,
        local_thermal_tripped: bool = False,
        local_queue_full: bool = False,
    ) -> RouteDecision:
        requested_model = str(payload.get("model") or "").strip()
        est_tokens = estimate_payload_tokens(payload)

        if is_xai_model(requested_model):
            return RouteDecision(
                target="xai",
                model=normalize_xai_model_name(requested_model, self.xai_cfg.default_model),
                reason="explicit_xai_model_prefix",
                estimated_tokens=est_tokens,
            )

        if self.xai_cfg.enabled:
            if local_thermal_tripped and self.xai_cfg.fallback_on_thermal_cutoff:
                return RouteDecision(
                    target="xai",
                    model=self.xai_cfg.default_model,
                    reason="local_thermal_cutoff_overflow",
                    estimated_tokens=est_tokens,
                )
            if local_queue_full and self.xai_cfg.fallback_on_queue_full:
                return RouteDecision(
                    target="xai",
                    model=self.xai_cfg.default_model,
                    reason="local_queue_saturated_overflow",
                    estimated_tokens=est_tokens,
                )
            if est_tokens >= self.xai_cfg.overflow_context_tokens:
                return RouteDecision(
                    target="xai",
                    model=self.xai_cfg.default_model,
                    reason="context_window_overflow",
                    estimated_tokens=est_tokens,
                )

        return RouteDecision(
            target="local",
            model=requested_model or "strata/qwen-pure",
            reason="local_gpu_default",
            estimated_tokens=est_tokens,
        )


def translate_anthropic_to_openai_chat(payload: dict[str, Any], target_model: str) -> dict[str, Any]:
    """Translate an Anthropic `/v1/messages` payload into OpenAI-compatible `/v1/chat/completions` for xAI."""
    messages: list[dict[str, Any]] = []
    system_prompt = payload.get("system")
    if isinstance(system_prompt, str) and system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt.strip()})
    elif isinstance(system_prompt, list):
        joined = "\n".join(
            str(blk.get("text") or "") for blk in system_prompt if isinstance(blk, dict) and blk.get("type") == "text"
        ).strip()
        if joined:
            messages.append({"role": "system", "content": joined})

    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if isinstance(content, list):
            text_parts = [
                str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"
            ]
            content = "\n".join(p for p in text_parts if p)
        messages.append({"role": role, "content": content or ""})

    out: dict[str, Any] = {
        "model": target_model,
        "messages": messages,
        "stream": bool(payload.get("stream", False)),
    }
    if "max_tokens" in payload:
        out["max_tokens"] = int(payload["max_tokens"])
    if "temperature" in payload:
        out["temperature"] = float(payload["temperature"])
    return out


class XaiUpstreamClient:
    """Thin zero-dependency HTTP client for xAI `/v1/chat/completions` & `/v1/responses`."""

    def __init__(
        self,
        cfg: XaiUpstreamConfig,
        *,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self._opener = opener or urllib.request.urlopen

    def forward_json(
        self,
        path: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Forward a sanitized JSON payload to xAI upstream with strict Bearer auth."""
        api_key = self.cfg.resolve_api_key()
        if not api_key:
            return 503, {
                "error": {
                    "code": "xai_api_key_missing",
                    "message": f"Environment variable {self.cfg.api_key_env} is not set.",
                }
            }

        target_model = normalize_xai_model_name(str(payload.get("model") or ""), self.cfg.default_model)
        if path in ("/v1/messages", "/v1/v1/messages"):
            upstream_path = "/chat/completions"
            body_dict = translate_anthropic_to_openai_chat(payload, target_model)
        elif path == "/v1/responses":
            upstream_path = "/responses"
            body_dict = {**payload, "model": target_model}
        else:
            upstream_path = "/chat/completions"
            body_dict = {**payload, "model": target_model}

        url = f"{self.cfg.base_url.rstrip('/')}{upstream_path}"
        req = urllib.request.Request(
            url=url,
            data=json.dumps(body_dict, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "User-Agent": "matrix-agent-os/strata-gateway",
            },
        )
        try:
            with self._opener(req, timeout=self.cfg.timeout_s) as resp:
                status = int(getattr(resp, "status", 200))
                raw = resp.read().decode("utf-8", errors="replace")
                return status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(err_body)
            except ValueError:
                parsed = {"error": {"code": "xai_http_error", "message": err_body[:400]}}
            return int(exc.code), parsed
        except Exception as exc:
            return 502, {"error": {"code": "xai_upstream_unreachable", "message": str(exc)}}
