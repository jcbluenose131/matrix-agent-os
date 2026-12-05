#!/usr/bin/env python3
"""
Matrix 系統：全生態雙卡細粒度顯存全局仲裁伺服器 (VRAM Arbiter v2.0)
==========================================================================
監聽連接埠: 127.0.0.1:18899 (Windows Task Scheduler 常駐背景服務)
核心能力：
  1. True Per-Device 排程 (`gpu0` = RTX 3080 / `gpu1` = RTX 3070 / `all`):
     - `gpu0` 與 `gpu1` 可平行並發不互鎖；`all` 同時鎖定雙卡。
  2. Strata /v1/status 實態感知 (`offline` / `loading` / `loaded_idle` / `loaded_busy` / `unloaded`):
     - 永不誤喚醒已卸載之 Strata 125B；僅當請求裝置與 Strata `gpu` 配置重疊時才執行退避，
       並等待 `/unload?wait=1` 安全握手 (>=10s)。
  3. Ollama 記憶向量模型永久豁免:
     - 驅逐 Ollama 生成模型時，嚴格保護名稱含 `embed` 或 `size_vram < 2.2 GB` 的模型
       （如 `qwen3-embedding:0.6b` 約 1.84 GB）。
  4. Anti-Wakeup 背景退讓閘門:
     - 若請求帶有 `priority="background"` 或 `yield_if_strata_active=True` 且目標卡上
       Strata 正處於載入或常駐狀態，立即回傳 `yield_strata` 而不搶卡。
  5. Keep-Alive 斷線即自動回收，杜絕死鎖。
"""

import json
import logging
import math
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Set, Tuple

HOST = "127.0.0.1"
PORT = 18899

STRATA_URL = os.environ.get("STRATA_URL", "http://127.0.0.1:8099").rstrip("/")
STRATA_CONFIG_PATH = os.environ.get(
    "STRATA_CONFIG_PATH", r"./config/strata.example.json"
)
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
COMFYUI_FREE_URL = os.environ.get("COMFYUI_FREE_URL", "http://127.0.0.1:8188/free")
HEAVY_OLLAMA_MIN_BYTES = 2_200_000_000

LOG_DIR = Path(os.environ.get("VRAM_ARBITER_LOG_DIR", str(Path.home() / ".matrix_agent_os" / "logs")))
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "vram_arbiter.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [VRAMArbiter-v2] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("VRAMArbiter")

# ==============================================================================
# Lock State
# ==============================================================================
_state_cond = threading.Condition()
_device_holders: Dict[str, Optional[Dict[str, Any]]] = {
    "gpu0": None,
    "gpu1": None,
}
_lock_counter = 0
_running = True
_start_ts = time.time()
_strata_loading_until = 0.0


def _parse_strata_gpus() -> Set[str]:
    """Read production Strata config dynamically to determine which GPU(s) Strata uses."""
    try:
        cfg_path = Path(STRATA_CONFIG_PATH)
        if not cfg_path.exists():
            cfg_path = Path("./config/strata.example.json")
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            raw_gpu = str(data.get("gpu", "0")).strip()
            devs: Set[str] = set()
            for part in raw_gpu.split(","):
                p = part.strip()
                if p == "0":
                    devs.add("gpu0")
                elif p == "1":
                    devs.add("gpu1")
            if devs:
                return devs
    except Exception as exc:
        logger.debug("Unable to parse %s: %s", STRATA_CONFIG_PATH, exc)
    return {"gpu0"}


def _target_devices(device: str) -> Set[str]:
    norm = str(device or "all").strip().lower()
    if norm == "gpu0":
        return {"gpu0"}
    if norm == "gpu1":
        return {"gpu1"}
    return {"gpu0", "gpu1"}


def _is_embedding_or_light(model_entry: Dict[str, Any]) -> bool:
    name = str(model_entry.get("name") or model_entry.get("model") or "").lower()
    if "embed" in name:
        return True
    vram_bytes = int(model_entry.get("size_vram") or model_entry.get("size") or 0)
    return 0 < vram_bytes < HEAVY_OLLAMA_MIN_BYTES


def query_strata_state(timeout: float = 0.35) -> Tuple[str, Dict[str, Any]]:
    """
    Lightweight probe against Strata `/v1/status` (never hits `/v1/chat/completions`,
    never wakes lazy-loaded Strata).
    Returns (state, payload_dict) where state in:
      offline | unloaded | loading | loaded_idle | loaded_busy
    """
    try:
        req = urllib.request.Request(f"{STRATA_URL}/v1/status", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        loaded = bool(data.get("loaded", False))
        loading = bool(data.get("loading", False))
        in_flight = int((data.get("activity") or {}).get("in_flight") or 0)
        if loading:
            return "loading", data
        if loaded:
            return ("loaded_busy" if in_flight > 0 else "loaded_idle"), data
        return "unloaded", data
    except urllib.error.HTTPError as exc:
        if exc.code == 503:
            return "loading", {"http_status": 503}
        return "offline", {"error": f"HTTP {exc.code}"}
    except socket.timeout:
        return "loading", {"error": "status_timeout"}
    except Exception as exc:
        return "offline", {"error": str(exc)}


def _evict_vram_competitors(client_name: str, target_devs: Set[str]) -> Dict[str, Any]:
    """
    Safely evict conflicting VRAM residents ONLY when needed for target_devs:
      - Strata (Port 8099): only if target_devs intersects Strata's GPU(s) and
        client is not Strata itself; checked via /v1/status first (never wakes).
      - ComfyUI (Port 8188): /free when acquiring gpu0 or all (unless client is comfyui).
      - Ollama (Port 11434): unload heavy models >= 2.2 GB, permanently sparing embed models.
    """
    actions: Dict[str, Any] = {"strata": "skipped", "comfyui": "skipped", "ollama": []}
    client_l = client_name.lower()
    strata_gpus = _parse_strata_gpus()

    # 1. Strata (Port 8099)
    if (target_devs & strata_gpus) and not client_l.startswith("strata"):
        st_state, st_data = query_strata_state(timeout=0.5)
        if st_state in ("loaded_idle", "loaded_busy", "loading"):
            if st_state == "loaded_busy":
                # Give active in-flight generation a brief grace window to complete cleanly
                grace_deadline = time.time() + 6.0
                while time.time() < grace_deadline:
                    st_state, st_data = query_strata_state(timeout=0.4)
                    if st_state != "loaded_busy":
                        break
                    time.sleep(0.4)
            try:
                req = urllib.request.Request(
                    f"{STRATA_URL}/unload?wait=1",
                    data=b"{}",
                    headers={"Content-Type": "application/json", "Origin": STRATA_URL},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=45.0) as resp:
                    actions["strata"] = f"unloaded_http_{resp.status}"
                logger.info("Evicted Strata (%s) cleanly for %s", actions["strata"], client_name)
            except Exception as exc:
                actions["strata"] = f"unload_err:{exc}"
                logger.warning("Strata unload attempt for %s failed: %s", client_name, exc)
        else:
            actions["strata"] = f"not_loaded:{st_state}"

    # 2. ComfyUI (Port 8188) - lives on gpu0/gpu1/all (--novram / dual-GPU decoded)
    if (target_devs & {"gpu0", "gpu1"}) and ("comfy" not in client_l):
        try:
            payload = json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8")
            req = urllib.request.Request(
                COMFYUI_FREE_URL,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                actions["comfyui"] = f"freed_http_{resp.status}"
        except Exception:
            actions["comfyui"] = "offline"

    # 3. Ollama heavy models (Port 11434) - ALWAYS spare `embed` & < 2.2 GB models
    if "ollama_embed" not in client_l:
        try:
            with urllib.request.urlopen(f"{OLLAMA_URL}/api/ps", timeout=1.5) as ps_resp:
                ps_data = json.loads(ps_resp.read().decode("utf-8"))
            for entry in ps_data.get("models", []):
                m_name = str(entry.get("name") or entry.get("model") or "").strip()
                if not m_name:
                    continue
                if _is_embedding_or_light(entry):
                    actions["ollama"].append(f"spared:{m_name}")
                    continue
                # Skip evicting the exact model if client explicitly tags itself with it
                if m_name.lower() in client_l:
                    actions["ollama"].append(f"kept_self:{m_name}")
                    continue
                unl_req = urllib.request.Request(
                    f"{OLLAMA_URL}/api/generate",
                    data=json.dumps({"model": m_name, "keep_alive": 0}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(unl_req, timeout=2.5):
                    actions["ollama"].append(f"evicted:{m_name}")
                    logger.info("Evicted heavy Ollama model %s for %s", m_name, client_name)
        except Exception:
            pass

    # 4. 27_vision VLM backoff (:1810 / :1811) -> downgrade to 250MB ONNX guardian mode
    if not client_l.startswith("27_vision"):
        vision_evicted = []
        for evict_url in (
            "http://127.0.0.1:1810/api/v1/vlm/arbiter-evict",
            "http://127.0.0.1:1811/unload",
        ):
            try:
                v_req = urllib.request.Request(
                    evict_url,
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(v_req, timeout=1.5):
                    vision_evicted.append(evict_url)
            except Exception:
                pass
        actions["vision_27"] = vision_evicted or "offline"

    # 5. 30_voice-input GPU1 backoff (:18910) -> full unload ASR + llama-server to 0 MiB VRAM
    if (target_devs & {"gpu1"}) and not client_l.startswith("30_voice"):
        try:
            voice_req = urllib.request.Request(
                f"http://127.0.0.1:18910/api/v1/arbiter-evict?reason=arbiter:{client_name}",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(voice_req, timeout=2.0) as vresp:
                actions["voice_30"] = f"evicted_http_{vresp.status}"
                logger.info("Evicted 30_voice-input GPU1 cleanly for %s", client_name)
        except Exception:
            actions["voice_30"] = "offline"

    return actions


def _safe_timeout(raw_val: Any, default: float = 180.0) -> float:
    try:
        val = float(default if raw_val is None else raw_val)
        if not math.isfinite(val):
            return default
        return max(0.5, min(val, 600.0))
    except (TypeError, ValueError):
        return default


def _preempt_background_holders(client_name: str, target_devs: Set[str], priority: str) -> None:
    """
    Preempt background warm-resident GPU1 holders (e.g., 27_vision:gpu1_vlm) BEFORE waiting
    in _acquire_devices(), breaking the chicken-and-egg deadlock when foreground tasks request gpu1/all.
    """
    if str(priority or "foreground").lower() == "background":
        return
    if "gpu1" not in target_devs:
        return
    if str(client_name or "").lower().startswith("27_vision"):
        return
    with _state_cond:
        holder_entry = _device_holders.get("gpu1")
        holder_client = str((holder_entry or {}).get("client") or "")
    if not holder_client.lower().startswith("27_vision"):
        return
    logger.info(
        "Preempting background gpu1 holder %s for foreground client %s via arbiter-evict",
        holder_client,
        client_name,
    )
    for evict_url in (
        "http://127.0.0.1:1810/api/v1/vlm/arbiter-evict",
        "http://127.0.0.1:1811/unload",
    ):
        try:
            v_req = urllib.request.Request(
                evict_url,
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(v_req, timeout=2.0):
                pass
        except Exception:
            pass
    # Wait up to 1.0s for polite release; if cross-process daemon socket still holds gpu1, forcibly reclaim it
    wait_end = time.time() + 1.0
    with _state_cond:
        while time.time() < wait_end:
            cur = _device_holders.get("gpu1")
            if cur is None or not str(cur.get("client") or "").lower().startswith("27_vision"):
                return
            _state_cond.wait(timeout=0.2)
        cur = _device_holders.get("gpu1")
        if cur is not None and str(cur.get("client") or "").lower().startswith("27_vision"):
            stale_conn = cur.get("conn")
            _device_holders["gpu1"] = None
            _state_cond.notify_all()
            logger.warning(
                "Force-reclaimed background gpu1 lock #%s (%s) for foreground client %s",
                cur.get("token"),
                cur.get("client"),
                client_name,
            )
            if stale_conn is not None:
                try:
                    stale_conn.close()
                except Exception:
                    pass


def _acquire_devices(
    client: str,
    device: str,
    timeout: float,
    conn: Optional[socket.socket] = None,
) -> Tuple[bool, Optional[int], str]:
    """Wait until all target_devs are free or timeout expires."""
    global _lock_counter
    target_devs = _target_devices(device)
    bounded_timeout = _safe_timeout(timeout, default=180.0)
    deadline = time.time() + bounded_timeout

    with _state_cond:
        while _running:
            conflicts = [
                f"{d}:{_device_holders[d]['client']}"
                for d in target_devs
                if _device_holders[d] is not None
            ]
            if not conflicts:
                _lock_counter += 1
                tok = _lock_counter
                now = time.time()
                entry = {
                    "client": client,
                    "device": device,
                    "token": tok,
                    "acquired_at": now,
                    "conn": conn,
                }
                for d in target_devs:
                    _device_holders[d] = entry
                return True, tok, ""

            remaining = deadline - time.time()
            if remaining <= 0:
                return False, None, ", ".join(conflicts)
            _state_cond.wait(timeout=min(remaining, 1.0))

    return False, None, "arbiter_stopping"


def _release_devices(token: int) -> bool:
    released = False
    with _state_cond:
        for d, entry in list(_device_holders.items()):
            if entry is not None and entry.get("token") == token:
                _device_holders[d] = None
                released = True
        if released:
            _state_cond.notify_all()
    return released


def _build_status_payload() -> Dict[str, Any]:
    global _strata_loading_until
    st_state, st_data = query_strata_state(timeout=0.35)
    now = time.time()
    with _state_cond:
        if st_state in ("loaded_idle", "loaded_busy"):
            _strata_loading_until = 0.0
        loading_active = now < _strata_loading_until
        effective_strata_state = "loading" if (loading_active and st_state == "unloaded") else st_state
        locks_view = {
            d: (
                {
                    "client": e["client"],
                    "device": e["device"],
                    "held_s": round(now - e["acquired_at"], 2),
                }
                if e is not None
                else None
            )
            for d, e in _device_holders.items()
        }
    return {
        "status": "ok",
        "version": "2.0",
        "uptime_s": round(now - _start_ts, 1),
        "strata_gpus": sorted(_parse_strata_gpus()),
        "strata_state": effective_strata_state,
        "strata_loading_active": loading_active,
        "strata_model": st_data.get("model") if isinstance(st_data, dict) else None,
        "locks": locks_view,
    }


def _send_json(conn: socket.socket, payload: Dict[str, Any]) -> None:
    conn.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))


def handle_client(conn: socket.socket, addr: Tuple[str, int]) -> None:
    held_token: Optional[int] = None
    client_label = f"unknown@{addr[1]}"

    try:
        conn.settimeout(15.0)
        buf = b""
        while _running:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
            if b"\n" not in buf:
                if len(buf) > 65536:
                    break
                continue

            line, buf = buf.split(b"\n", 1)
            raw = line.decode("utf-8", errors="replace").strip()
            if not raw:
                continue

            if raw.startswith("GET "):
                payload = _build_status_payload()
                payload["locked"] = any(v is not None for v in payload.get("locks", {}).values())
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                http_resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
                    b"Connection: close\r\n\r\n" + body
                )
                conn.sendall(http_resp)
                break

            try:
                req = json.loads(raw)
            except json.JSONDecodeError:
                _send_json(conn, {"status": "error", "message": "Invalid JSON"})
                continue

            action = str(req.get("action") or "").lower()

            if action == "status":
                _send_json(conn, _build_status_payload())
                if held_token is None and not buf:
                    break
                continue

            if action == "mark_strata_loading":
                global _strata_loading_until
                clear_flag = bool(req.get("clear", False))
                with _state_cond:
                    if clear_flag:
                        _strata_loading_until = 0.0
                    else:
                        try:
                            ttl_s = float(req.get("ttl_s", 120.0))
                        except Exception:
                            ttl_s = 120.0
                        ttl_s = max(5.0, min(ttl_s, 180.0))
                        _strata_loading_until = time.time() + ttl_s
                    loading_active = time.time() < _strata_loading_until
                logger.info(
                    "Strata loading marker updated by %s: active=%s",
                    req.get("client", f"client@{addr[1]}"),
                    loading_active,
                )
                _send_json(conn, {"status": "ok", "strata_loading_active": loading_active})
                continue

            if action == "evict":
                devs = _target_devices(req.get("device", "all"))
                res = _evict_vram_competitors(str(req.get("client", "manual_evict")), devs)
                _send_json(conn, {"status": "ok", "evictions": res})
                continue

            if action == "acquire":
                client_label = str(req.get("client") or req.get("module") or f"client@{addr[1]}")
                raw_dev = req.get("device")
                if raw_dev is None and "gpu_index" in req:
                    try:
                        raw_dev = f"gpu{int(req['gpu_index'])}"
                    except Exception:
                        raw_dev = "all"
                device = str(raw_dev or "all").lower()
                timeout = _safe_timeout(req.get("timeout"), default=180.0)
                priority = str(req.get("priority") or "foreground").lower()
                yield_flag = bool(req.get("yield_if_strata_active", False)) or (
                    priority == "background"
                )
                target_devs = _target_devices(device)
                strata_gpus = _parse_strata_gpus()

                # Background anti-wakeup yield when Strata actively owns or is loading an overlapping GPU
                if yield_flag and (target_devs & strata_gpus):
                    st_state, _ = query_strata_state(timeout=0.35)
                    with _state_cond:
                        if st_state in ("loaded_idle", "loaded_busy"):
                            _strata_loading_until = 0.0
                        loading_active = time.time() < _strata_loading_until
                    if loading_active and st_state == "unloaded":
                        st_state = "loading"
                    if st_state in ("loading", "loaded_idle", "loaded_busy"):
                        logger.info(
                            "Yielded background lock request %s (%s) due to Strata=%s",
                            client_label,
                            device,
                            st_state,
                        )
                        _send_json(
                            conn,
                            {
                                "status": "yield_strata",
                                "strata_state": st_state,
                                "holder": "strata:8099",
                            },
                        )
                        break

                _preempt_background_holders(client_label, target_devs, priority)
                ok, tok, holder_desc = _acquire_devices(client_label, device, timeout, conn=conn)
                if not ok or tok is None:
                    logger.warning(
                        "Timeout waiting for %s lock for %s (held by %s)",
                        device,
                        client_label,
                        holder_desc,
                    )
                    _send_json(conn, {"status": "timeout", "holder": holder_desc})
                    break

                held_token = tok
                evict_res = _evict_vram_competitors(client_label, target_devs)
                logger.info(
                    "Granted %s lock #%d to %s (evictions=%s)",
                    device,
                    tok,
                    client_label,
                    evict_res,
                )
                _send_json(
                    conn,
                    {
                        "status": "granted",
                        "client": client_label,
                        "device": device,
                        "token": tok,
                        "evictions": evict_res,
                    },
                )
                # Keep socket open cleanly until client releases or disconnects
                conn.settimeout(None)

            elif action == "release":
                if held_token is not None and _release_devices(held_token):
                    logger.info("Released lock #%d cleanly from %s", held_token, client_label)
                    held_token = None
                _send_json(conn, {"status": "released"})
                break
            else:
                _send_json(conn, {"status": "error", "message": f"Unknown action: {action}"})

    except (ConnectionResetError, BrokenPipeError, OSError):
        pass
    except Exception as exc:
        logger.error("Unexpected client handler error (%s): %s", client_label, exc)
    finally:
        if held_token is not None:
            if _release_devices(held_token):
                logger.warning(
                    "Auto-reclaimed lock #%d after disconnect of %s",
                    held_token,
                    client_label,
                )
        try:
            conn.close()
        except Exception:
            pass


def shutdown_handler(_signum, _frame) -> None:
    global _running
    logger.info("Received shutdown signal; stopping VRAM Arbiter v2...")
    _running = False
    with _state_cond:
        _state_cond.notify_all()


def main() -> None:
    signal.signal(signal.SIGINT, shutdown_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, shutdown_handler)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((HOST, PORT))
    except OSError as exc:
        logger.error("Failed to bind %s:%d (another arbiter running?): %s", HOST, PORT, exc)
        sys.exit(1)

    srv.listen(32)
    srv.settimeout(1.0)
    logger.info(
        "VRAM Arbiter v2.0 online on %s:%d (strata_gpus=%s)",
        HOST,
        PORT,
        sorted(_parse_strata_gpus()),
    )

    try:
        while _running:
            try:
                conn, addr = srv.accept()
                t = threading.Thread(target=handle_client, args=(conn, addr), daemon=True)
                t.start()
            except socket.timeout:
                continue
            except Exception as exc:
                if _running:
                    logger.error("Accept loop error: %s", exc)
    finally:
        try:
            srv.close()
        except Exception:
            pass
        logger.info("VRAM Arbiter v2.0 stopped cleanly.")


if __name__ == "__main__":
    main()
