"""Persistent VRAM Arbiter Lease Manager, 2-Stage Thermal Guard & 6-Step Atomic Restore.

Key invariants (see ARCHITECTURE_ADR.md):
  1. Never mutates openclaw.json or opencode.json.
  2. Holds persistent TCP socket lock on VRAM Arbiter (:18899) with client="strata_gateway:*"
     across the entire active + 600s idle lease window, protecting Laptop's 200K KV cache while
     letting vram_arbiter evict ComfyUI, heavy Ollama, and 27_vision VLM (sparing embed models).
  3. Conditional CPU memory plane (:18898): only sheds when AvailPhys < 58 GiB or AvailCommit < 86 GiB;
     restores automatically on release if shed.
  4. Two-stage thermal & 390W PSU protection:
     - Stage 1 Soft Pacing (GPU1 >= 74C or GPU0 >= 78C): 5-15s inter-request cooldown (preserves KV).
     - Stage 2 Hard Cutoff (GPU1 >= 79C or GPU0 >= 83C or Total Power > 395W sustained > 5s):
       emergency unload + 503 cooldown until GPU1 <= 65C and GPU0 <= 70C.
  5. 15s Reconciler Watchdog + Loopback 1s local-release Kill-Switch for Desktop sovereignty.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

for _cand in (r".", "."):
    if os.path.isdir(_cand) and _cand not in sys.path:
        sys.path.insert(0, _cand)
try:
    import vram_client  # type: ignore  # CodeGraph static edge to canonical VRAM client
except Exception:
    vram_client = None

from strata_gateway.config import GatewayConfig, resolve_openclaw_config
from strata_gateway.telemetry import (
    AntiSleepGuard,
    GpuSnapshot,
    get_host_memory_status,
    query_gpus,
    summarize_gpus,
)

logger = logging.getLogger("strata_gateway.lease")

CPU_EMBED_MODEL = "qwen3-embedding:0.6b"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")


class GatewayUnavailableError(RuntimeError):
    """Raised when pre-flight, thermal cutoff, or loading fails with an HTTP-mappable error."""

    def __init__(self, code: str, message: str, status_code: int = 503, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after


class StrataLeaseManager:
    """Thread-safe lifecycle coordinator for Strata 125B (:8099) and VRAM Arbiter (:18899)."""

    def __init__(
        self,
        cfg: GatewayConfig,
        *,
        query_gpus_fn: Callable[[], list[GpuSnapshot]] = query_gpus,
        get_mem_fn: Callable[[], dict[str, Any]] = get_host_memory_status,
        anti_sleep: AntiSleepGuard | None = None,
        enable_watchdog: bool = True,
    ) -> None:
        self.cfg = cfg
        self._query_gpus = query_gpus_fn
        self._get_mem = get_mem_fn
        self._anti_sleep = anti_sleep or AntiSleepGuard()

        self._lock = threading.RLock()
        self._state = "IDLE_STANDBY"
        self._lease_id: str | None = None
        self._lease_holder: str | None = None
        self._lease_acquired_at: float = 0.0
        self._last_active_at: float = 0.0
        self._arbiter_sock: socket.socket | None = None
        self._cpu_plane_shed: bool = False
        self._active_requests: int = 0
        self._thermal_cooldown: bool = False
        self._thermal_reason: str = ""
        self._power_over_since: float | None = None
        self._last_restore_report: dict[str, Any] | None = None
        self._last_thermal_check: dict[str, Any] = {}

        self._stop_event = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        if enable_watchdog:
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop,
                name="strata-gateway-watchdog",
                daemon=True,
            )
            self._watchdog_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            self._watchdog_thread.join(timeout=2.0)
        # Cleanly release arbiter lock & anti-sleep on daemon shutdown
        with self._lock:
            self._release_arbiter_lock_unlocked()
            self._anti_sleep.set_prevent_sleep(False)

    # ------------------------------------------------------------------
    # Low-level Strata & Arbiter helpers (overridable in tests)
    # ------------------------------------------------------------------
    def query_strata_state(self, timeout: float = 0.5) -> tuple[str, dict[str, Any]]:
        if vram_client is not None:
            return vram_client.query_strata_state(self.cfg.strata_url, timeout=timeout)
        try:
            req = urllib.request.Request(f"{self.cfg.strata_url}/v1/status", method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("loading"):
                return "loading", data
            if data.get("loaded"):
                inflight = int((data.get("activity") or {}).get("in_flight") or 0)
                return ("loaded_busy" if inflight > 0 else "loaded_idle"), data
            return "unloaded", data
        except urllib.error.HTTPError as exc:
            return ("loading" if exc.code == 503 else "offline"), {"error": f"HTTP {exc.code}"}
        except (socket.timeout, TimeoutError):
            return "loading", {"error": "status_timeout"}
        except Exception as exc:
            return "offline", {"error": str(exc)}

    def _notify_arbiter_loading(self, active: bool, ttl_s: float = 180.0) -> None:
        try:
            with socket.create_connection((self.cfg.arbiter_host, self.cfg.arbiter_port), timeout=0.8) as s:
                s.settimeout(1.2)
                payload = {
                    "action": "mark_strata_loading",
                    "client": f"strata_gateway:{self._lease_id or 'boot'}",
                    "clear": (not active),
                    "ttl_s": min(max(ttl_s, 10.0), 180.0),
                }
                s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
                s.recv(4096)
        except Exception:
            pass

    def _acquire_arbiter_lock_unlocked(self, lease_id: str, timeout_s: float = 12.0) -> tuple[bool, str]:
        if self._arbiter_sock is not None:
            return True, "already_held"
        client_name = f"strata_gateway:{lease_id}"
        try:
            sock = socket.create_connection((self.cfg.arbiter_host, self.cfg.arbiter_port), timeout=1.2)
            sock.settimeout(timeout_s + 15.0)
            payload = {
                "action": "acquire",
                "client": client_name,
                "device": "all",
                "priority": "foreground",
                "timeout": timeout_s,
            }
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
            raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
            resp = json.loads(raw.splitlines()[0]) if raw else {}
            status = str(resp.get("status", "")).lower()
            if status == "granted":
                sock.settimeout(None)
                self._arbiter_sock = sock
                return True, f"granted_token_{resp.get('token')}"
            sock.close()
            return False, f"arbiter_{status}:{resp.get('holder', '')}"
        except (ConnectionRefusedError, OSError) as exc:
            # Fail-Open fallback only if Arbiter daemon itself is offline; evict competitors locally
            if vram_client is not None:
                vram_client.evict_local_llms(include_strata=False, include_comfyui=True, include_ollama=True)
            self._evict_vision_direct()
            return True, f"arbiter_offline_fail_open:{exc}"

    def _evict_vision_direct(self) -> None:
        for url in (
            "http://127.0.0.1:1810/api/v1/vlm/arbiter-evict",
            "http://127.0.0.1:1811/unload",
        ):
            try:
                req = urllib.request.Request(
                    url,
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=1.5):
                    pass
            except Exception:
                pass

    def _release_arbiter_lock_unlocked(self) -> bool:
        sock = self._arbiter_sock
        self._arbiter_sock = None
        if sock is None:
            return False
        try:
            sock.settimeout(1.2)
            sock.sendall((json.dumps({"action": "release", "client": f"strata_gateway:{self._lease_id}"}) + "\n").encode("utf-8"))
            sock.recv(1024)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass
        return True

    def _set_cpu_memory_plane(self, active: bool) -> tuple[bool, str]:
        cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        if not active:
            notes: list[str] = []
            try:
                cmd = (
                    ["wsl", "-d", "Ubuntu", "-u", "user", "--", "systemctl", "--user", "stop", "matrix-cpu-reranker.service"]
                    if os.name == "nt"
                    else ["systemctl", "--user", "stop", "matrix-cpu-reranker.service"]
                )
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=12, creationflags=cflags)
                notes.append("reranker=stopped" if proc.returncode == 0 else f"reranker_rc={proc.returncode}")
            except Exception as exc:
                notes.append(f"reranker_err={exc}")
            try:
                req = urllib.request.Request(
                    f"{OLLAMA_URL}/api/embed",
                    data=json.dumps(
                        {"model": CPU_EMBED_MODEL, "input": " ", "keep_alive": 0, "options": {"num_gpu": 0}}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=6.0) as resp:
                    resp.read()
                notes.append("embedder=unloaded")
            except Exception as exc:
                notes.append(f"embedder_skip={exc}")
            return True, ", ".join(notes)

        try:
            cmd = (
                ["wsl", "-d", "Ubuntu", "-u", "user", "--", "systemctl", "--user", "--no-block", "start", "matrix-cpu-reranker.service"]
                if os.name == "nt"
                else ["systemctl", "--user", "--no-block", "start", "matrix-cpu-reranker.service"]
            )
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=12, creationflags=cflags)
            return (proc.returncode == 0), ("reranker=restarted" if proc.returncode == 0 else f"reranker_rc={proc.returncode}")
        except Exception as exc:
            return False, f"reranker_start_err={exc}"

    def _strata_post_load(self, timeout_s: float) -> None:
        req = urllib.request.Request(
            f"{self.cfg.strata_url}/load",
            data=b"{}",
            headers={"Content-Type": "application/json", "Origin": self.cfg.strata_url},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            resp.read()

    def _strata_post_unload(self, timeout_s: float) -> int:
        req = urllib.request.Request(
            f"{self.cfg.strata_url}/unload?wait=1",
            data=b"{}",
            headers={"Content-Type": "application/json", "Origin": self.cfg.strata_url},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            resp.read()
            return int(resp.status)

    # ------------------------------------------------------------------
    # Thermal & Power Evaluation (2-Stage: Soft Pacing -> Hard Cutoff)
    # ------------------------------------------------------------------
    def evaluate_thermal(self, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        gpus = self._query_gpus()
        summary = summarize_gpus(gpus)
        g0 = next((g for g in gpus if g.index == 0), None)
        g1 = next((g for g in gpus if g.index == 1), None)
        total_w = float(summary.get("total_power_w") or 0.0)

        with self._lock:
            # Sustained total power > hard wall check
            if total_w > self.cfg.power_hard_total_w:
                if self._power_over_since is None:
                    self._power_over_since = ts
            else:
                self._power_over_since = None
            power_hard = (
                self._power_over_since is not None
                and (ts - self._power_over_since) >= self.cfg.power_hard_sustain_s
            )

            temp_hard = (
                (g1 is not None and g1.temp_c >= self.cfg.thermal_hard_gpu1_c)
                or (g0 is not None and g0.temp_c >= self.cfg.thermal_hard_gpu0_c)
            )
            temp_soft = (
                (g1 is not None and g1.temp_c >= self.cfg.thermal_soft_gpu1_c)
                or (g0 is not None and g0.temp_c >= self.cfg.thermal_soft_gpu0_c)
            )
            temp_resumed = (
                (g1 is None or g1.temp_c <= self.cfg.thermal_resume_gpu1_c)
                and (g0 is None or g0.temp_c <= self.cfg.thermal_resume_gpu0_c)
            )

            if temp_hard or power_hard:
                reasons = []
                if g1 is not None and g1.temp_c >= self.cfg.thermal_hard_gpu1_c:
                    reasons.append(f"GPU1={g1.temp_c:.0f}C>={self.cfg.thermal_hard_gpu1_c:.0f}C")
                if g0 is not None and g0.temp_c >= self.cfg.thermal_hard_gpu0_c:
                    reasons.append(f"GPU0={g0.temp_c:.0f}C>={self.cfg.thermal_hard_gpu0_c:.0f}C")
                if power_hard:
                    reasons.append(f"Power={total_w:.1f}W>{self.cfg.power_hard_total_w:.0f}W")
                self._thermal_cooldown = True
                self._thermal_reason = ", ".join(reasons)
                verdict = "hard_cutoff"
            elif self._thermal_cooldown:
                if temp_resumed and not power_hard:
                    self._thermal_cooldown = False
                    self._thermal_reason = ""
                    verdict = "ok"
                else:
                    verdict = "cooldown_active"
            elif temp_soft:
                verdict = "soft_pacing"
            else:
                verdict = "ok"

            result = {
                "verdict": verdict,
                "reason": self._thermal_reason,
                "pause_s": self.cfg.thermal_soft_pause_s if verdict == "soft_pacing" else 0.0,
                "gpu0_temp_c": g0.temp_c if g0 else None,
                "gpu1_temp_c": g1.temp_c if g1 else None,
                "total_power_w": total_w,
                "gpu_summary": summary,
            }
            self._last_thermal_check = result
            return result

    # ------------------------------------------------------------------
    # Lease Acquisition, Preload, Soft Pacing & 6-Step Atomic Restore
    # ------------------------------------------------------------------
    def ensure_ready_for_request(
        self,
        caller_label: str,
        *,
        on_progress: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Ensure Strata 125B is loaded under persistent :18899 lock and safe thermally."""
        # 1. Thermal gate first
        therm = self.evaluate_thermal()
        if therm["verdict"] in ("hard_cutoff", "cooldown_active"):
            if therm["verdict"] == "hard_cutoff":
                self.release_lease(reason=f"thermal_hard_cutoff:{therm['reason']}", force=False)
            raise GatewayUnavailableError(
                "thermal_cooldown",
                f"GPU thermal/power safety guard active ({therm['reason']}); cooling down to <= {self.cfg.thermal_resume_gpu1_c:.0f}C.",
                status_code=503,
                retry_after=30,
            )

        # Stage 1 soft thermal pacing between requests (preserves 200K KV cache!)
        if therm["verdict"] == "soft_pacing" and therm["pause_s"] > 0:
            pause_s = float(therm["pause_s"])
            logger.warning(
                "Thermal soft pacing (GPU0=%sC, GPU1=%sC): pausing %.1fs before next request",
                therm["gpu0_temp_c"],
                therm["gpu1_temp_c"],
                pause_s,
            )
            end_ts = time.time() + pause_s
            while time.time() < end_ts:
                if on_progress:
                    on_progress(f"thermal-pacing {int(max(1, end_ts - time.time()))}s")
                time.sleep(min(2.0, max(0.1, end_ts - time.time())))

        with self._lock:
            st_state, st_data = self.query_strata_state(timeout=0.5)
            if st_state == "offline":
                raise GatewayUnavailableError(
                    "strata_offline",
                    "Strata Server (127.0.0.1:8099) is offline. Start Scheduled Task 'Matrix_Strata_Server'.",
                    status_code=503,
                    retry_after=15,
                )

            # Fast path: already loaded AND we already hold the persistent arbiter lock
            if st_state in ("loaded_idle", "loaded_busy") and self._arbiter_sock is not None:
                self._last_active_at = time.time()
                self._state = "ACTIVE_LEASE"
                return {"reused": True, "lease_id": self._lease_id, "strata_state": st_state}

            # Need to acquire lease (and possibly load Strata)
            lease_id = self._lease_id or secrets.token_hex(4)
            self._lease_id = lease_id
            self._lease_holder = caller_label
            self._state = "PREFLIGHT"

            # Check Host RAM before acquiring lock if Strata is not yet loaded
            needs_load = st_state not in ("loaded_idle", "loaded_busy")
            if needs_load:
                mem = self._get_mem()
                if mem.get("available"):
                    avail_commit = float(mem["avail_commit_gb"])
                    avail_phys = float(mem["avail_phys_gb"])
                    if avail_commit < self.cfg.min_avail_commit_gb:
                        self._state = "IDLE_STANDBY"
                        self._lease_id = None
                        raise GatewayUnavailableError(
                            "insufficient_host_commit_ram",
                            f"Host commit RAM too low for Strata 125B ({avail_commit:.1f} GiB < {self.cfg.min_avail_commit_gb:.0f} GiB).",
                            status_code=503,
                            retry_after=30,
                        )
                    # Conditional CPU memory plane shed ONLY under RAM pressure
                    if (
                        avail_phys < self.cfg.shed_cpu_plane_phys_gb
                        or avail_commit < self.cfg.shed_cpu_plane_commit_gb
                    ):
                        logger.info(
                            "Host RAM pressure (phys=%.1f GiB, commit=%.1f GiB); shedding :18898 CPU memory plane",
                            avail_phys,
                            avail_commit,
                        )
                        self._set_cpu_memory_plane(active=False)
                        self._cpu_plane_shed = True

            # Acquire persistent :18899 VRAM Arbiter lock (evicts ComfyUI, heavy Ollama, 27_vision VLM)
            self._state = "ACQUIRING_LEASE"
            if needs_load:
                self._notify_arbiter_loading(active=True, ttl_s=self.cfg.load_timeout_s)
            ok_lock, lock_note = self._acquire_arbiter_lock_unlocked(lease_id, timeout_s=12.0)
            if not ok_lock:
                self._notify_arbiter_loading(active=False)
                self._rollback_preflight_unlocked()
                raise GatewayUnavailableError(
                    "vram_arbiter_busy",
                    f"VRAM Arbiter denied GPU lock ({lock_note}). Another local foreground GPU task is running.",
                    status_code=503,
                    retry_after=15,
                )

            # Post-eviction unmanaged GPU occupancy guard (e.g., Windows DXGI game on RTX 5070)
            if needs_load:
                gpus = self._query_gpus()
                if len(gpus) >= 2:
                    g0 = next((g for g in gpus if g.index == 0), None)
                    g1 = next((g for g in gpus if g.index == 1), None)
                    if (
                        (g0 is not None and g0.mem_free_mib < self.cfg.min_gpu0_free_mib)
                        or (g1 is not None and g1.mem_free_mib < self.cfg.min_gpu1_free_mib)
                    ):
                        # Brief settle retry in case evicted process is still freeing CUDA buffers
                        time.sleep(1.5)
                        gpus = self._query_gpus()
                        g0 = next((g for g in gpus if g.index == 0), None)
                        g1 = next((g for g in gpus if g.index == 1), None)
                        if (
                            (g0 is not None and g0.mem_free_mib < self.cfg.min_gpu0_free_mib)
                            or (g1 is not None and g1.mem_free_mib < self.cfg.min_gpu1_free_mib)
                        ):
                            self._notify_arbiter_loading(active=False)
                            self._rollback_preflight_unlocked()
                            raise GatewayUnavailableError(
                                "gpu_occupied_by_local_app",
                                f"Insufficient free VRAM after eviction (GPU0 free={g0.mem_free_mib if g0 else '?'} MiB, "
                                f"GPU1 free={g1.mem_free_mib if g1 else '?'} MiB). Close local game/CUDA app first.",
                                status_code=503,
                                retry_after=30,
                            )

            self._anti_sleep.set_prevent_sleep(True)
            now = time.time()
            self._lease_acquired_at = now
            self._last_active_at = now

            if not needs_load:
                self._state = "ACTIVE_LEASE"
                return {"reused": True, "lease_id": lease_id, "lock": lock_note}

            # Trigger Strata /load and wait with optional SSE progress callback
            self._state = "LOADING_STRATA"

        # Perform blocking load outside self._lock so status probes stay responsive
        load_err: str | None = None
        if st_state != "loading":
            load_thread_err: list[str] = []

            def _do_load() -> None:
                try:
                    self._strata_post_load(timeout_s=max(self.cfg.load_timeout_s, 120.0))
                except Exception as exc:
                    load_thread_err.append(str(exc))

            lt = threading.Thread(target=_do_load, daemon=True)
            lt.start()
            deadline = time.time() + self.cfg.load_timeout_s
            while time.time() < deadline:
                cur_state, _ = self.query_strata_state(timeout=0.5)
                if cur_state in ("loaded_idle", "loaded_busy"):
                    break
                if on_progress:
                    on_progress("strata-loading")
                time.sleep(2.0)
            else:
                load_err = f"Strata cold load timed out after {self.cfg.load_timeout_s:.0f}s ({'; '.join(load_thread_err)})"
        else:
            deadline = time.time() + self.cfg.load_timeout_s
            while time.time() < deadline:
                cur_state, _ = self.query_strata_state(timeout=0.5)
                if cur_state in ("loaded_idle", "loaded_busy"):
                    break
                if on_progress:
                    on_progress("strata-loading")
                time.sleep(2.0)
            else:
                load_err = f"Strata loading did not complete within {self.cfg.load_timeout_s:.0f}s"

        with self._lock:
            self._notify_arbiter_loading(active=False)
            if load_err:
                self._rollback_preflight_unlocked()
                raise GatewayUnavailableError("strata_load_failed", load_err, status_code=503, retry_after=15)
            self._state = "ACTIVE_LEASE"
            self._last_active_at = time.time()
            return {"reused": False, "lease_id": lease_id, "lock": lock_note}

    def _rollback_preflight_unlocked(self) -> None:
        self._release_arbiter_lock_unlocked()
        if self._cpu_plane_shed:
            self._set_cpu_memory_plane(active=True)
            self._cpu_plane_shed = False
        self._anti_sleep.set_prevent_sleep(False)
        self._lease_id = None
        self._lease_holder = None
        self._state = "IDLE_STANDBY"

    def begin_request(self) -> None:
        with self._lock:
            self._active_requests += 1
            self._last_active_at = time.time()

    def end_request(self) -> None:
        with self._lock:
            self._active_requests = max(0, self._active_requests - 1)
            self._last_active_at = time.time()

    def verify_ecosystem_invariants(self) -> dict[str, Any]:
        """Step 6 read-only invariant check: OpenClaw config/gateway + 27_vision + reranker."""
        report: dict[str, Any] = {
            "openclaw_config_intact": False,
            "openclaw_primary": None,
            "openclaw_has_strata_fallback": False,
            "openclaw_gateway_up": False,
            "vision_27_up": False,
            "cpu_reranker_up": False,
        }
        oc_path = resolve_openclaw_config()
        try:
            if oc_path.is_file():
                oc = json.loads(oc_path.read_text(encoding="utf-8"))
                mblk = oc.get("agents", {}).get("defaults", {}).get("model", {})
                primary = mblk.get("primary")
                fallbacks = mblk.get("fallbacks") or []
                report["openclaw_primary"] = primary
                report["openclaw_has_strata_fallback"] = any("strata/" in str(fb) for fb in fallbacks)
                report["openclaw_config_intact"] = bool(primary and report["openclaw_has_strata_fallback"])
        except Exception as exc:
            report["openclaw_config_error"] = str(exc)

        for key, port in (
            ("openclaw_gateway_up", self.cfg.openclaw_gateway_port),
            ("cpu_reranker_up", self.cfg.reranker_port),
        ):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.6):
                    report[key] = True
            except OSError:
                report[key] = False

        try:
            req = urllib.request.Request(self.cfg.vision_status_url, method="GET")
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                report["vision_27_up"] = (200 <= resp.status < 400)
        except Exception:
            report["vision_27_up"] = False

        return report

    def release_lease(self, reason: str = "manual_release", force: bool = False) -> dict[str, Any]:
        """Execute 6-step deterministic atomic restore and return structured receipt."""
        logger.info("Executing 6-step atomic release (reason=%s, force=%s)", reason, force)
        receipt: dict[str, Any] = {
            "ok": True,
            "reason": reason,
            "force": force,
            "steps": {},
        }

        with self._lock:
            self._state = "DRAINING"

        # Step 1: Graceful drain until in_flight == 0 (unless force=True)
        if not force:
            drain_deadline = time.time() + self.cfg.drain_timeout_s
            while time.time() < drain_deadline:
                st_state, st_data = self.query_strata_state(timeout=0.5)
                in_flight = int((st_data.get("activity") or {}).get("in_flight") or 0) if isinstance(st_data, dict) else 0
                with self._lock:
                    local_active = self._active_requests
                if in_flight == 0 and local_active == 0:
                    receipt["steps"]["1_drain"] = "clean"
                    break
                time.sleep(0.5)
            else:
                receipt["steps"]["1_drain"] = "timeout_still_busy"
                with self._lock:
                    self._state = "ACTIVE_LEASE"
                receipt["ok"] = False
                return receipt
        else:
            receipt["steps"]["1_drain"] = "skipped_force"

        # Step 2: Unload Strata 125B via POST /unload?wait=1 (45s timeout + 15s poll)
        st_before, _ = self.query_strata_state(timeout=0.5)
        if st_before in ("loaded_idle", "loaded_busy", "loading"):
            try:
                code = self._strata_post_unload(timeout_s=self.cfg.unload_timeout_s)
                receipt["steps"]["2_strata_unload"] = f"http_{code}"
            except Exception as exc:
                poll_end = time.time() + 15.0
                unloaded = False
                while time.time() < poll_end:
                    st_chk, _ = self.query_strata_state(timeout=0.5)
                    if st_chk in ("unloaded", "offline"):
                        unloaded = True
                        break
                    time.sleep(0.8)
                if unloaded:
                    receipt["steps"]["2_strata_unload"] = "unloaded_after_poll"
                else:
                    receipt["steps"]["2_strata_unload"] = f"error:{exc}"
                    receipt["ok"] = False
        else:
            receipt["steps"]["2_strata_unload"] = f"already_{st_before}"

        # Step 3: Verify VRAM reclaimed via nvidia-smi
        gpus_after = self._query_gpus()
        max_used = max((g.mem_used_mib for g in gpus_after), default=0)
        receipt["steps"]["3_vram_reclaimed"] = {
            "ok": max_used <= self.cfg.reclaimed_vram_max_mib or not gpus_after,
            "max_gpu_used_mib": max_used,
        }

        # Step 4 & 5: Release :18899 lock, clear loading marker, restore :18898 if shed, clear anti-sleep
        with self._lock:
            released_sock = self._release_arbiter_lock_unlocked()
            self._notify_arbiter_loading(active=False)
            receipt["steps"]["4_arbiter_lock"] = "released" if released_sock else "not_held"

            if self._cpu_plane_shed:
                ok_cpu, cpu_msg = self._set_cpu_memory_plane(active=True)
                self._cpu_plane_shed = False
                receipt["steps"]["5_cpu_plane"] = f"restored:{ok_cpu}:{cpu_msg}"
            else:
                receipt["steps"]["5_cpu_plane"] = "untouched_still_active"

            self._anti_sleep.set_prevent_sleep(False)
            self._lease_id = None
            self._lease_holder = None
            self._lease_acquired_at = 0.0
            self._state = "IDLE_STANDBY"

        # Step 6: Read-only ecosystem invariant check
        receipt["steps"]["6_ecosystem_invariants"] = self.verify_ecosystem_invariants()
        with self._lock:
            self._last_restore_report = receipt
        return receipt

    # ------------------------------------------------------------------
    # Background Watchdog (15s Reconciler + 600s Idle Reaper + Thermal)
    # ------------------------------------------------------------------
    def _watchdog_loop(self) -> None:
        while not self._stop_event.wait(timeout=self.cfg.reconcile_interval_s):
            try:
                self.reconcile_once()
            except Exception as exc:
                logger.error("Watchdog reconcile error: %s", exc)

    def reconcile_once(self, now: float | None = None) -> str:
        ts = time.time() if now is None else now
        with self._lock:
            has_lease = self._arbiter_sock is not None or self._lease_id is not None
            state = self._state
            active_reqs = self._active_requests
            last_act = self._last_active_at

        if not has_lease and not self._thermal_cooldown:
            return "idle"

        # Evaluate thermal/power continuously while leased or cooling down
        therm = self.evaluate_thermal(now=ts)
        if has_lease and therm["verdict"] == "hard_cutoff":
            self.release_lease(reason=f"watchdog_thermal_cutoff:{therm['reason']}", force=False)
            return "thermal_unloaded"

        if not has_lease:
            return f"cooldown:{therm['verdict']}"

        if state == "LOADING_STRATA":
            return "loading"

        # External unload reconciliation (e.g. Desktop user ran 釋放_Strata_記憶體.bat or Strata 1800s auto-unload)
        st_state, st_data = self.query_strata_state(timeout=0.5)
        in_flight = int((st_data.get("activity") or {}).get("in_flight") or 0) if isinstance(st_data, dict) else 0
        if st_state in ("unloaded", "offline") and active_reqs == 0 and in_flight == 0:
            logger.info("Reconciler detected external Strata unload (%s); reclaiming gateway lock immediately", st_state)
            self.release_lease(reason=f"external_unload_reconciled:{st_state}", force=True)
            return "reconciled_external_unload"

        # Soft idle TTL reaper (default 600s)
        idle_s = ts - last_act if last_act > 0 else 0.0
        if active_reqs == 0 and in_flight == 0 and idle_s >= self.cfg.idle_release_s:
            logger.info("Lease idle for %.1fs >= %.0fs; triggering 6-step atomic release", idle_s, self.cfg.idle_release_s)
            self.release_lease(reason=f"idle_ttl_expired:{int(idle_s)}s", force=False)
            return "idle_released"

        return "active"

    # ------------------------------------------------------------------
    # Zero-Wakeup Status Telemetry
    # ------------------------------------------------------------------
    def get_status(self, detailed: bool = True) -> dict[str, Any]:
        st_state, st_data = self.query_strata_state(timeout=0.4)
        now = time.time()
        with self._lock:
            idle_s = round(now - self._last_active_at, 1) if self._lease_id and self._last_active_at > 0 else 0.0
            ttl_rem = max(0.0, round(self.cfg.idle_release_s - idle_s, 1)) if self._lease_id else 0.0
            base: dict[str, Any] = {
                "service": "strata-gateway",
                "version": self.cfg.version,
                "state": self._state,
                "strata_state": st_state,
                "strata_model": st_data.get("model") if isinstance(st_data, dict) else None,
                "lease_active": self._lease_id is not None,
                "active_requests": self._active_requests,
                "idle_seconds": idle_s,
                "idle_ttl_remaining_s": ttl_rem,
                "thermal_cooldown": self._thermal_cooldown,
                "anti_sleep_active": self._anti_sleep.active,
            }
            if detailed:
                base.update(
                    {
                        "lease_id": self._lease_id,
                        "lease_holder": self._lease_holder,
                        "arbiter_lock_held": self._arbiter_sock is not None,
                        "cpu_plane_shed": self._cpu_plane_shed,
                        "thermal_reason": self._thermal_reason,
                        "host_memory": self._get_mem(),
                        "gpus": summarize_gpus(self._query_gpus()),
                        "last_restore_report": self._last_restore_report,
                    }
                )
            return base
