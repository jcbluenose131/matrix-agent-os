"""HTTP/1.1 & SSE Streaming Reverse Proxy Server for strata-gateway (Port 18900)."""
from __future__ import annotations

import http.client
import json
import logging
import os
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from strata_gateway.auth import KeyPrincipal, KeyStore, extract_api_key
from strata_gateway.config import DEFAULT_AUDIT_LOG, GatewayConfig
from strata_gateway.lease_manager import GatewayUnavailableError, StrataLeaseManager
from strata_gateway.sanitizer import ImageSanitizationError, sanitize_request_payload

logger = logging.getLogger("strata_gateway.server")

# Strict API path whitelist (Blocks Strata /settings, /config, /unload, /load, /v1/vram, /metrics, /mcp)
INFERENCE_PATHS = frozenset(
    {
        "/v1/chat/completions",
        "/v1/messages",
        "/v1/v1/messages",
        "/v1/responses",
    }
)
COUNT_TOKEN_PATHS = frozenset(
    {
        "/v1/messages/count_tokens",
        "/v1/v1/messages/count_tokens",
    }
)


class FairInferenceQueue:
    """Bounded FIFO admission queue preventing concurrency storms on single-slot Strata."""

    def __init__(self, max_queue_size: int = 4) -> None:
        self._max_queue = max(1, int(max_queue_size))
        self._cond = threading.Condition()
        self._busy = False
        self._waiting = 0
        self._queue: list[int] = []
        self._ticket_seq = 0

    def stats(self) -> dict[str, int]:
        with self._cond:
            return {"busy": int(self._busy), "waiting": self._waiting, "max_queue": self._max_queue}

    def acquire(
        self,
        *,
        timeout_s: float = 300.0,
        on_wait: Any = None,
    ) -> tuple[bool, int]:
        with self._cond:
            if not self._busy and not self._queue:
                self._busy = True
                return True, 0
            if self._waiting >= self._max_queue:
                return False, self._waiting
            self._ticket_seq += 1
            my_ticket = self._ticket_seq
            self._queue.append(my_ticket)
            self._waiting += 1
            deadline = time.time() + timeout_s
            try:
                while self._busy or (self._queue and self._queue[0] != my_ticket):
                    pos = self._queue.index(my_ticket) + 1 if my_ticket in self._queue else 1
                    rem = deadline - time.time()
                    if rem <= 0:
                        return False, pos
                    if on_wait:
                        on_wait(f"queued-position-{pos}")
                    self._cond.wait(timeout=min(3.0, rem))
                self._busy = True
                if my_ticket in self._queue:
                    self._queue.remove(my_ticket)
                return True, 0
            finally:
                self._waiting = max(0, self._waiting - 1)
                if my_ticket in self._queue:
                    self._queue.remove(my_ticket)

    def release(self) -> None:
        with self._cond:
            self._busy = False
            self._cond.notify_all()


class GatewayAuditLogger:
    """Append-only structured JSONL audit log (never logs API keys or prompt text)."""

    def __init__(self, path: Path = DEFAULT_AUDIT_LOG) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, event: dict[str, Any]) -> None:
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), **event}
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self._lock:
            try:
                with open(self._path, "a", encoding="utf-8") as f:
                    f.write(line)
            except OSError:
                pass


class StrataGatewayHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        cfg: GatewayConfig,
        key_store: KeyStore,
        lease_mgr: StrataLeaseManager,
        audit_logger: GatewayAuditLogger | None = None,
    ) -> None:
        self.cfg = cfg
        self.key_store = key_store
        self.lease_mgr = lease_mgr
        self.fifo = FairInferenceQueue(max_queue_size=cfg.max_queue_size)
        self.audit = audit_logger or GatewayAuditLogger()
        super().__init__(server_address, StrataGatewayHandler)


class StrataGatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        logger.debug("%s - %s", self.client_address[0], format % args)

    @property
    def srv(self) -> StrataGatewayHTTPServer:
        return self.server  # type: ignore[return-value]

    def _client_ip(self) -> str:
        ip = str(self.client_address[0])
        if ip.startswith("::ffff:"):
            return ip[7:]
        return ip

    def _is_loopback(self) -> bool:
        return self._client_ip() in ("127.0.0.1", "::1")

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _error_json(
        self,
        status: int,
        code: str,
        message: str,
        *,
        is_anthropic: bool = False,
        retry_after: int | None = None,
    ) -> None:
        hdrs = {"Retry-After": str(retry_after)} if retry_after else None
        if is_anthropic:
            body = {"type": "error", "error": {"type": code, "message": message}}
        else:
            body = {"error": {"type": code, "code": code, "message": message}}
        self._send_json(status, body, headers=hdrs)

    def _check_source_and_auth(self, *, is_anthropic: bool = False) -> KeyPrincipal | None:
        ip = self._client_ip()
        if not self.srv.cfg.ip_allowed(ip):
            self.srv.audit.log({"event": "cidr_blocked", "ip": ip, "path": self.path})
            self._error_json(403, "source_ip_forbidden", f"Source IP {ip} is outside allowed CIDRs.", is_anthropic=is_anthropic)
            return None

        token = extract_api_key(self.headers)
        principal, reason = self.srv.key_store.authenticate(token, ip)
        if principal is None:
            self.srv.audit.log({"event": "auth_failed", "ip": ip, "path": self.path, "reason": reason})
            if reason.startswith("rate_limited:"):
                ra = int(reason.split(":", 1)[1])
                self._error_json(429, "rate_limited", "Too many failed authentication attempts.", is_anthropic=is_anthropic, retry_after=ra)
            else:
                self._error_json(401, "unauthorized", "Missing or invalid API key.", is_anthropic=is_anthropic)
            return None
        return principal

    def _read_body(self) -> bytes:
        cl = self.headers.get("Content-Length")
        if cl is None:
            return b""
        try:
            length = int(cl)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if length < 0 or length > self.srv.cfg.max_body_bytes:
            raise OverflowError(f"Request body {length} exceeds max_body_bytes ({self.srv.cfg.max_body_bytes})")
        return self.rfile.read(length) if length > 0 else b""

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/v1/gateway/ping":
            ip = self._client_ip()
            if not self.srv.cfg.ip_allowed(ip):
                self._error_json(403, "source_ip_forbidden", "Forbidden")
                return
            self._send_json(200, {"status": "ok", "service": "strata-gateway", "version": self.srv.cfg.version})
            return

        if path == "/v1/gateway/status":
            principal = self._check_source_and_auth()
            if principal is None:
                return
            st = self.srv.lease_mgr.get_status(detailed=principal.is_admin)
            st["queue"] = self.srv.fifo.stats()
            st["principal"] = {"key_id": principal.key_id, "role": principal.role, "label": principal.label}
            self._send_json(200, st)
            return

        if path in ("/v1/models", "/models"):
            principal = self._check_source_and_auth()
            if principal is None:
                return
            models = list(self.srv.cfg.all_models() if principal.is_admin else principal.allowed_models)
            now_ts = int(time.time())
            data = [
                {
                    "id": mid,
                    "object": "model",
                    "created": now_ts,
                    "owned_by": "matrix-strata-125b",
                    "context_window": 262144,
                }
                for mid in models
            ]
            self._send_json(200, {"object": "list", "data": data})
            return

        # All other Strata native GET endpoints (/settings, /config, /metrics, /api/requests, /mcp) blocked!
        self._error_json(404, "not_found", f"Endpoint {path!r} is not exposed by strata-gateway.")

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/")
        qs = parse_qs(parsed.query)
        is_anthropic = path in ("/v1/messages", "/v1/v1/messages", "/v1/messages/count_tokens", "/v1/v1/messages/count_tokens")

        # Loopback-only 1-second Desktop Sovereignty Kill-Switch (for 釋放_Strata_記憶體.bat)
        if path == "/v1/gateway/local-release":
            if not self._is_loopback():
                self.srv.audit.log({"event": "local_release_denied", "ip": self._client_ip()})
                self._error_json(403, "loopback_only", "local-release is strictly restricted to desktop 127.0.0.1.")
                return
            force = str((qs.get("force") or ["1"])[0]).lower() in ("1", "true", "yes")
            receipt = self.srv.lease_mgr.release_lease(reason="desktop_local_kill_switch", force=force)
            self.srv.audit.log({"event": "local_release", "ip": self._client_ip(), "ok": receipt.get("ok")})
            self._send_json(200 if receipt.get("ok") else 409, receipt)
            return

        # Admin lifecycle endpoints
        if path == "/v1/gateway/preload":
            principal = self._check_source_and_auth()
            if principal is None:
                return
            if not principal.is_admin:
                self._error_json(403, "admin_required", "Preload requires an admin API key.")
                return
            try:
                res = self.srv.lease_mgr.ensure_ready_for_request(f"{principal.label}@{self._client_ip()}")
                self.srv.audit.log({"event": "preload", "key_id": principal.key_id, "ip": self._client_ip(), "res": res})
                self._send_json(200, {"status": "ready", **res})
            except GatewayUnavailableError as exc:
                self._error_json(exc.status_code, exc.code, exc.message, retry_after=exc.retry_after)
            return

        if path == "/v1/gateway/release":
            principal = self._check_source_and_auth()
            if principal is None:
                return
            if not principal.is_admin:
                self._error_json(403, "admin_required", "Release requires an admin API key.")
                return
            force = str((qs.get("force") or ["0"])[0]).lower() in ("1", "true", "yes")
            receipt = self.srv.lease_mgr.release_lease(reason=f"api_release:{principal.key_id}", force=force)
            self.srv.audit.log({"event": "api_release", "key_id": principal.key_id, "ip": self._client_ip(), "ok": receipt.get("ok")})
            self._send_json(200 if receipt.get("ok") else 409, receipt)
            return

        if path in COUNT_TOKEN_PATHS:
            principal = self._check_source_and_auth(is_anthropic=True)
            if principal is None:
                return
            self._forward_lightweight_json(path, principal, is_anthropic=True)
            return

        if path not in INFERENCE_PATHS:
            self._error_json(404, "not_found", f"Endpoint {path!r} is not exposed by strata-gateway.", is_anthropic=is_anthropic)
            return

        # Authenticated inference path
        principal = self._check_source_and_auth(is_anthropic=is_anthropic)
        if principal is None:
            return

        try:
            raw_body = self._read_body()
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be an object.")
        except OverflowError as exc:
            self._error_json(413, "payload_too_large", str(exc), is_anthropic=is_anthropic)
            return
        except Exception as exc:
            self._error_json(400, "invalid_json", str(exc), is_anthropic=is_anthropic)
            return

        # Enforce per-key model authorization
        req_model = str(payload.get("model") or "strata/qwen-pure")
        if not principal.can_use_model(req_model, self.srv.cfg):
            self.srv.audit.log(
                {"event": "model_denied", "key_id": principal.key_id, "ip": self._client_ip(), "model": req_model}
            )
            self._error_json(
                403,
                "model_forbidden",
                f"API key role {principal.role!r} is not permitted to use model {req_model!r}.",
                is_anthropic=is_anthropic,
            )
            return

        # Enforce strict multimodal image Base64 sanitization (blocks local file paths & SSRF URLs)
        try:
            img_stats = sanitize_request_payload(
                payload,
                max_images=self.srv.cfg.max_images_per_request,
                max_image_bytes=self.srv.cfg.max_image_bytes,
            )
        except ImageSanitizationError as exc:
            self.srv.audit.log(
                {
                    "event": "image_blocked",
                    "key_id": principal.key_id,
                    "ip": self._client_ip(),
                    "code": exc.code,
                    "path": path,
                }
            )
            self._error_json(400, exc.code, exc.message, is_anthropic=is_anthropic)
            return

        is_stream = bool(payload.get("stream", False))
        self._handle_inference(
            path=path,
            raw_body=raw_body,
            req_model=req_model,
            principal=principal,
            is_stream=is_stream,
            is_anthropic=is_anthropic,
            img_stats=img_stats,
        )

    def _forward_lightweight_json(self, path: str, principal: KeyPrincipal, *, is_anthropic: bool) -> None:
        try:
            raw_body = self._read_body()
        except OverflowError as exc:
            self._error_json(413, "payload_too_large", str(exc), is_anthropic=is_anthropic)
            return
        except Exception as exc:
            self._error_json(400, "invalid_request", str(exc), is_anthropic=is_anthropic)
            return

        parsed_up = urlsplit(self.srv.cfg.strata_url)
        conn = http.client.HTTPConnection(parsed_up.hostname or "127.0.0.1", parsed_up.port or 8099, timeout=30.0)
        try:
            hdrs = {"Content-Type": "application/json", "Content-Length": str(len(raw_body))}
            if self.headers.get("anthropic-version"):
                hdrs["anthropic-version"] = str(self.headers["anthropic-version"])
            conn.request("POST", path, body=raw_body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.getheader("Content-Type") or "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as exc:
            self._error_json(502, "upstream_error", f"Strata upstream error: {exc}", is_anthropic=is_anthropic)
        finally:
            conn.close()

    def _handle_inference(
        self,
        *,
        path: str,
        raw_body: bytes,
        req_model: str,
        principal: KeyPrincipal,
        is_stream: bool,
        is_anthropic: bool,
        img_stats: dict[str, int],
    ) -> None:
        t0 = time.time()
        sse_headers_sent = False

        def _send_sse_progress(phase: str) -> None:
            nonlocal sse_headers_sent
            if not is_stream:
                return
            try:
                if not sse_headers_sent:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    sse_headers_sent = True
                self.wfile.write(f": strata-gateway {phase}\n\n".encode("utf-8"))
                self.wfile.flush()
            except OSError:
                pass

        # Fast-reject if thermal hard cooldown is already active BEFORE queueing
        therm = self.srv.lease_mgr.evaluate_thermal()
        if therm["verdict"] in ("hard_cutoff", "cooldown_active"):
            self._error_json(
                503,
                "thermal_cooldown",
                f"GPU thermal/power guard active ({therm['reason']}); retry after cooldown.",
                is_anthropic=is_anthropic,
                retry_after=30,
            )
            return

        # Acquire bounded FIFO slot (max_queue_size=4)
        acquired, q_pos = self.srv.fifo.acquire(timeout_s=300.0, on_wait=_send_sse_progress)
        if not acquired:
            self._error_json(
                429,
                "queue_full",
                f"Strata single-slot inference queue is full (waiting={q_pos}); retry shortly.",
                is_anthropic=is_anthropic,
                retry_after=5,
            )
            return

        self.srv.lease_mgr.begin_request()
        upstream_conn: http.client.HTTPConnection | None = None
        http_status = 500
        try:
            # Ensure Strata is loaded under persistent :18899 VRAM lock + soft thermal pacing
            self.srv.lease_mgr.ensure_ready_for_request(
                f"{principal.label}@{self._client_ip()}",
                on_progress=_send_sse_progress,
            )

            parsed_up = urlsplit(self.srv.cfg.strata_url)
            upstream_conn = http.client.HTTPConnection(
                parsed_up.hostname or "127.0.0.1",
                parsed_up.port or 8099,
                timeout=600.0,
            )
            up_headers = {
                "Content-Type": "application/json",
                "Content-Length": str(len(raw_body)),
                "Accept": self.headers.get("Accept") or ("text/event-stream" if is_stream else "application/json"),
            }
            for passthrough in ("anthropic-version", "anthropic-beta", "OpenAI-Beta"):
                val = self.headers.get(passthrough)
                if val:
                    up_headers[passthrough] = str(val)

            upstream_conn.request("POST", path, body=raw_body, headers=up_headers)
            up_resp = upstream_conn.getresponse()
            http_status = int(up_resp.status)
            ctype = up_resp.getheader("Content-Type") or ("text/event-stream" if is_stream else "application/json")

            if is_stream and "text/event-stream" in ctype.lower():
                if not sse_headers_sent:
                    self.send_response(http_status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    sse_headers_sent = True
                while True:
                    chunk = up_resp.read(4096)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        # Client disconnected -> immediately close upstream to cancel Strata generation
                        upstream_conn.close()
                        upstream_conn = None
                        break
                self.close_connection = True
            else:
                data = up_resp.read()
                if sse_headers_sent:
                    # Fallback if upstream returned JSON error after SSE keepalive already started
                    err_evt = f"data: {data.decode('utf-8', errors='replace')}\n\n".encode("utf-8")
                    self.wfile.write(err_evt)
                    self.wfile.flush()
                    self.close_connection = True
                else:
                    self.send_response(http_status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
        except GatewayUnavailableError as exc:
            http_status = exc.status_code
            if sse_headers_sent:
                err_payload = json.dumps({"error": {"code": exc.code, "message": exc.message}}, ensure_ascii=False)
                try:
                    self.wfile.write(f"data: {err_payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except OSError:
                    pass
                self.close_connection = True
            else:
                self._error_json(exc.status_code, exc.code, exc.message, is_anthropic=is_anthropic, retry_after=exc.retry_after)
        except Exception as exc:
            http_status = 502
            if sse_headers_sent:
                err_payload = json.dumps({"error": {"code": "upstream_error", "message": str(exc)}}, ensure_ascii=False)
                try:
                    self.wfile.write(f"data: {err_payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except OSError:
                    pass
                self.close_connection = True
            else:
                self._error_json(502, "upstream_error", f"Strata upstream proxy error: {exc}", is_anthropic=is_anthropic)
        finally:
            if upstream_conn is not None:
                try:
                    upstream_conn.close()
                except Exception:
                    pass
            self.srv.lease_mgr.end_request()
            self.srv.fifo.release()
            self.srv.audit.log(
                {
                    "event": "inference",
                    "key_id": principal.key_id,
                    "role": principal.role,
                    "ip": self._client_ip(),
                    "path": path,
                    "model": req_model,
                    "stream": is_stream,
                    "images": img_stats.get("images_checked", 0),
                    "status": http_status,
                    "elapsed_s": round(time.time() - t0, 2),
                }
            )
