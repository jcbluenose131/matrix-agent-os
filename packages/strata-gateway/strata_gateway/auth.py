"""Per-role Bearer / x-api-key authentication and IP rate limiting for strata-gateway."""
from __future__ import annotations

import collections
import dataclasses
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from strata_gateway.config import DEFAULT_KEYS_PATH, GatewayConfig


@dataclasses.dataclass(frozen=True)
class KeyPrincipal:
    key_id: str
    role: str  # "admin" | "standard"
    label: str
    allowed_models: tuple[str, ...]

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def can_use_model(self, model_name: str, cfg: GatewayConfig) -> bool:
        norm = (model_name or "").strip().lower()
        if not norm:
            return True
        if self.is_admin:
            return norm in {m.lower() for m in cfg.all_models()}
        allowed = {m.lower() for m in self.allowed_models}
        if "uncensored" in norm and not any("uncensored" in m for m in allowed):
            return False
        return norm in allowed


def _hash_token(salt: str, token: str) -> str:
    return hashlib.sha256(f"{salt}:{token}".encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            tf.flush()
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


class KeyStore:
    """Thread-safe salted SHA-256 key store with per-IP brute-force protection."""

    def __init__(
        self,
        keys_path: Path = DEFAULT_KEYS_PATH,
        cfg: GatewayConfig | None = None,
    ) -> None:
        self._path = Path(keys_path)
        self._cfg = cfg or GatewayConfig()
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._mtime: float = -1.0
        self._failures: dict[str, collections.deque[float]] = collections.defaultdict(collections.deque)
        self._banned_until: dict[str, float] = {}
        self.reload()

    def reload(self) -> None:
        with self._lock:
            if not self._path.is_file():
                self._entries = {}
                self._mtime = -1.0
                return
            st = self._path.stat()
            if st.st_mtime == self._mtime:
                return
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self._entries = dict(data.get("keys") or {})
            self._mtime = st.st_mtime

    def _save_unlocked(self) -> None:
        payload = {
            "schema_version": 1,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "keys": self._entries,
        }
        _atomic_write_json(self._path, payload)
        if self._path.is_file():
            self._mtime = self._path.stat().st_mtime

    def create_key(self, role: str, label: str) -> tuple[str, str]:
        role_norm = role.strip().lower()
        if role_norm not in ("admin", "standard"):
            raise ValueError(f"Unsupported role: {role!r} (expected 'admin' or 'standard')")
        key_id = f"{role_norm}_{secrets.token_hex(4)}"
        token = f"sk-strata-gw-{role_norm}-{secrets.token_urlsafe(24)}"
        salt = secrets.token_hex(16)
        allowed = list(self._cfg.all_models() if role_norm == "admin" else self._cfg.pure_models)
        with self._lock:
            self.reload()
            self._entries[key_id] = {
                "role": role_norm,
                "label": label.strip() or key_id,
                "salt": salt,
                "sha256": _hash_token(salt, token),
                "allowed_models": allowed,
                "enabled": True,
                "created_at": datetime.now().isoformat(timespec="seconds"),
            }
            self._save_unlocked()
        return key_id, token

    def revoke_key(self, key_id: str) -> bool:
        with self._lock:
            self.reload()
            entry = self._entries.get(key_id)
            if not entry:
                return False
            entry["enabled"] = False
            entry["revoked_at"] = datetime.now().isoformat(timespec="seconds")
            self._save_unlocked()
            return True

    def list_keys(self) -> list[dict[str, Any]]:
        with self._lock:
            self.reload()
            out = []
            for kid, entry in sorted(self._entries.items()):
                out.append(
                    {
                        "key_id": kid,
                        "role": entry.get("role"),
                        "label": entry.get("label"),
                        "enabled": bool(entry.get("enabled", True)),
                        "allowed_models": list(entry.get("allowed_models") or []),
                        "created_at": entry.get("created_at"),
                        "revoked_at": entry.get("revoked_at"),
                    }
                )
            return out

    def is_banned(self, client_ip: str, now: float | None = None) -> tuple[bool, int]:
        ts = time.time() if now is None else now
        with self._lock:
            until = self._banned_until.get(client_ip, 0.0)
            if ts < until:
                return True, max(1, int(until - ts))
            self._banned_until.pop(client_ip, None)
            return False, 0

    def record_failure(self, client_ip: str, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._lock:
            dq = self._failures[client_ip]
            dq.append(ts)
            cutoff = ts - 60.0
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self._cfg.auth_fail_max_per_min:
                self._banned_until[client_ip] = ts + float(self._cfg.auth_ban_seconds)
                dq.clear()

    def authenticate(self, raw_token: str | None, client_ip: str) -> tuple[KeyPrincipal | None, str]:
        banned, retry_after = self.is_banned(client_ip)
        if banned:
            return None, f"rate_limited:{retry_after}"

        token = (raw_token or "").strip()
        if not token:
            self.record_failure(client_ip)
            return None, "missing_api_key"

        with self._lock:
            self.reload()
            for kid, entry in self._entries.items():
                if not entry.get("enabled", True):
                    continue
                salt = str(entry.get("salt") or "")
                expected = str(entry.get("sha256") or "")
                actual = _hash_token(salt, token)
                if hmac.compare_digest(actual, expected):
                    return (
                        KeyPrincipal(
                            key_id=kid,
                            role=str(entry.get("role", "standard")),
                            label=str(entry.get("label", kid)),
                            allowed_models=tuple(entry.get("allowed_models") or self._cfg.pure_models),
                        ),
                        "ok",
                    )

        self.record_failure(client_ip)
        return None, "invalid_api_key"


def extract_api_key(headers: Any) -> str:
    """Extract token from Authorization: Bearer <tok> or x-api-key: <tok>."""
    auth = str(headers.get("Authorization") or headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    xkey = str(headers.get("x-api-key") or headers.get("X-API-Key") or "").strip()
    if xkey:
        return xkey
    return ""
