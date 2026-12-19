#!/usr/bin/env python3
"""Matrix OpenMyMemo Hot Buffer, MCP Server & Synology Anti-Wear Coarse Mirror Syncer.

Implements `CoarseMirrorSyncer` protocol:
  - Runtime hot writes stay 100% on local NVMe (`~/.openmymemo`,
    outside Synology Drive monitoring).
  - Coalesces curated/canonical memories into at most 6 topic Markdown files:
    `profile.md`, `architecture.md`, `lessons.md`, `workflows.md`, `decisions.md`, `handoff_digest.md`.
  - Enforces a 15-minute (900s) debounce lock + per-file SHA-256 diff before
    atomically writing to `./openmymemo_mirror` and
    WSL2 Ext4 native `~/.agent_mesh/memory/openmymemo`.
  - Provides `--mcp-stdio` (MCP server for OpenCode & Antigravity) and
    `--serve-ui` (`http://127.0.0.1:8787` audit dashboard).
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import math
import os
import re
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SHARED_ROOT = Path(__file__).resolve().parents[1]
if str(SHARED_ROOT) not in sys.path:
    sys.path.insert(0, str(SHARED_ROOT))

from openmymemo_mcp.contracts import (
    CoarseMirrorReceipt,
    CoarseMirrorSyncer,
    MemorySourcePlatform,
    MemoryTrustTier,
    MirrorSyncReason,
    NasSyncStormGuardError,
    SharedMemoryRecord,
)

TOPIC_GROUPS: tuple[str, ...] = (
    "profile",
    "architecture",
    "lessons",
    "workflows",
    "decisions",
    "handoff_digest",
)

DEBOUNCE_SECONDS = 900.0  # 15 minutes
DEFAULT_SOVEREIGN_HOST = ""


def _current_hostname_upper() -> str:
    override = os.environ.get("OPENMYMEMO_HOST_OVERRIDE")
    if override and override.strip():
        return override.strip().upper()
    return (os.environ.get("COMPUTERNAME") or socket.gethostname() or "").strip().upper()


def _is_sovereign_mirror_writer(mirror_dir: Path) -> tuple[bool, str]:
    """Enforce Desktop Flagship write sovereignty for the shared Synology mirror."""
    canonical_mirror = (SHARED_ROOT / "openmymemo_mirror").resolve()
    try:
        is_prod_mirror = mirror_dir.resolve() == canonical_mirror
    except OSError:
        is_prod_mirror = str(mirror_dir).rstrip("\\/").lower().endswith("openmymemo_mirror")
    if not is_prod_mirror:
        return True, "isolated_test_mirror"
    sovereign = os.environ.get("OPENMYMEMO_SOVEREIGN_HOST", DEFAULT_SOVEREIGN_HOST).strip().upper()
    if not sovereign:
        return True, "sovereignty_unrestricted"
    current = _current_hostname_upper()
    if current == sovereign:
        return True, f"sovereign_host:{current}"
    return False, f"non_sovereign_host:{current or 'UNKNOWN'}!=sovereign:{sovereign}"


def _resolve_paths() -> tuple[Path, Path, Path]:
    wsl_user = os.environ.get("MATRIX_WSL_USER", "user")
    if os.name == "nt":
        hot_dir = Path(os.environ.get("OPENMYMEMO_HOME") or str(Path.home() / ".openmymemo_hot"))
        mirror_dir = SHARED_ROOT / "openmymemo_mirror"
        wsl_dir = Path(rf"\\wsl.localhost\Ubuntu\home\{wsl_user}\.openclaw\agents\main\memory\openmymemo")
    else:
        win_prof = os.environ.get("MATRIX_WIN_USER", wsl_user)
        hot_dir = Path(os.environ.get("OPENMYMEMO_HOME") or f"/mnt/c/Users/{win_prof}/.openmymemo_hot")
        mirror_dir = SHARED_ROOT / "openmymemo_mirror"
        wsl_dir = Path.home() / ".openclaw" / "agents" / "main" / "memory" / "openmymemo"
    return hot_dir, mirror_dir, wsl_dir


DEFAULT_SEED_MEMORIES: tuple[dict[str, Any], ...] = ()


MAX_RECORD_CHARS = 32_768
MAX_TOPIC_FILE_BYTES = 850_000  # Stay safely below corpus-indexer.js 1,000,000B cutoff
_INPROC_LOCK = threading.RLock()


@contextmanager
def _hot_buffer_lock(hot_dir: Path):
    """Thread + cross-process advisory lock preventing TOCTOU lost updates on memories.jsonl."""
    hot_dir.mkdir(parents=True, exist_ok=True)
    lock_path = hot_dir / ".hot_buffer.lock"
    with _INPROC_LOCK:
        fh = open(lock_path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                fh.write(b"\x00")
                fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            fh.close()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(data)
            tf.flush()
        for attempt in range(8):
            try:
                os.replace(tmp_path, path)
                tmp_path = None
                break
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.015 * (attempt + 1))
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


class MatrixCoarseMirrorSyncer(CoarseMirrorSyncer):
    def __init__(
        self,
        hot_dir: Path | None = None,
        mirror_dir: Path | None = None,
        wsl_dir: Path | None = None,
    ) -> None:
        h, m, w = _resolve_paths()
        self.hot_dir = hot_dir or h
        self.mirror_dir = mirror_dir or m
        self.wsl_dir = wsl_dir or w
        self.hot_dir.mkdir(parents=True, exist_ok=True)
        self.memories_file = self.hot_dir / "memories.jsonl"
        self.state_file = self.hot_dir / "sync_state.json"
        self._ensure_seeded()

    def _ensure_seeded(self) -> None:
        # Fast-path read without lock when memories.jsonl already has all canonical seeds up to date
        if self.memories_file.exists() and self.state_file.exists():
            quick_existing = {r.record_id: r for r in self.load_records()}
            all_fresh = True
            for item in DEFAULT_SEED_MEMORIES:
                rid = item["record_id"]
                sha = hashlib.sha256(item["content"].encode("utf-8")).hexdigest()
                if rid not in quick_existing or quick_existing[rid].content_sha256 != sha:
                    all_fresh = False
                    break
            if all_fresh:
                return
        with _hot_buffer_lock(self.hot_dir):
            existing = self.load_records()
            by_id = {r.record_id: r for r in existing}
            now_iso = datetime.now(timezone.utc).isoformat()
            changed = False
            for item in DEFAULT_SEED_MEMORIES:
                rid = item["record_id"]
                content = item["content"]
                sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
                if rid not in by_id or by_id[rid].content_sha256 != sha:
                    by_id[rid] = SharedMemoryRecord(
                        record_id=rid,
                        topic_group=item["topic_group"],
                        source_platform=MemorySourcePlatform(item["source_platform"]),
                        trust_tier=MemoryTrustTier(item["trust_tier"]),
                        module_tags=tuple(item["module_tags"]),
                        content=content,
                        content_sha256=sha,
                        created_at_iso=by_id[rid].created_at_iso if rid in by_id else now_iso,
                        updated_at_iso=now_iso,
                        superseded_by=None,
                        dedupe_key=f"seed:{rid}",
                    )
                    changed = True
            if changed:
                self.save_records(list(by_id.values()))
            if not self.state_file.exists():
                _atomic_write(
                    self.state_file,
                    json.dumps({"last_sync_epoch": 0.0, "topic_hashes": {}}, indent=2).encode("utf-8"),
                )

    def load_records(self) -> list[SharedMemoryRecord]:
        if not self.memories_file.exists():
            return []
        out: list[SharedMemoryRecord] = []
        for raw in self.memories_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                t_group = str(d.get("topic_group") or "decisions")
                if t_group not in TOPIC_GROUPS:
                    t_group = "decisions"
                out.append(
                    SharedMemoryRecord(
                        record_id=str(d["record_id"]),
                        topic_group=t_group,
                        source_platform=MemorySourcePlatform(d["source_platform"]),
                        trust_tier=MemoryTrustTier(d.get("trust_tier", "curated")),
                        module_tags=tuple(d.get("module_tags") or ()),
                        content=str(d.get("content") or ""),
                        content_sha256=str(d.get("content_sha256") or ""),
                        created_at_iso=str(d.get("created_at_iso") or ""),
                        updated_at_iso=str(d.get("updated_at_iso") or ""),
                        superseded_by=d.get("superseded_by"),
                        dedupe_key=d.get("dedupe_key"),
                    )
                )
            except Exception:
                continue
        return out

    def save_records(self, records: list[SharedMemoryRecord]) -> None:
        lines = []
        for r in records:
            lines.append(
                json.dumps(
                    {
                        "record_id": r.record_id,
                        "topic_group": r.topic_group if r.topic_group in TOPIC_GROUPS else "decisions",
                        "source_platform": r.source_platform.value,
                        "trust_tier": r.trust_tier.value,
                        "module_tags": list(r.module_tags),
                        "content": r.content,
                        "content_sha256": r.content_sha256,
                        "created_at_iso": r.created_at_iso,
                        "updated_at_iso": r.updated_at_iso,
                        "superseded_by": r.superseded_by,
                        "dedupe_key": r.dedupe_key,
                    },
                    ensure_ascii=False,
                )
            )
        _atomic_write(self.memories_file, ("\n".join(lines) + "\n").encode("utf-8"))

    @staticmethod
    def validate_platform(source_platform: str | MemorySourcePlatform | None) -> MemorySourcePlatform:
        """Strictly validate source_platform; never silently fall back to ANTIGRAVITY."""
        if isinstance(source_platform, MemorySourcePlatform):
            return source_platform
        if source_platform is None or not isinstance(source_platform, str) or not source_platform.strip():
            allowed = ", ".join(p.value for p in MemorySourcePlatform)
            raise ValueError(f"source_platform is required and must be one of: {allowed}")
        raw = source_platform.strip()
        try:
            return MemorySourcePlatform(raw)
        except ValueError as exc:
            allowed = ", ".join(p.value for p in MemorySourcePlatform)
            raise ValueError(f"Invalid source_platform '{raw}'; expected one of: {allowed}") from exc

    @staticmethod
    def extract_auto_dedupe_key(content: str, topic_group: str) -> str | None:
        """Deterministically extract a logical entity key from structured headers to prevent iterative duplicates."""
        head = content.strip()[:220]
        m_task = re.search(r"(?:^|\[\s*)Task\s*#(\d+)\b", head, re.IGNORECASE)
        if m_task:
            return f"auto:task:{m_task.group(1)}:{topic_group}"
        m_mod = re.search(r"^\[\s*Module\s+(\d+)\s*:", head, re.IGNORECASE)
        if m_mod:
            return f"auto:module:{m_mod.group(1)}:{topic_group}"
        if topic_group == "handoff_digest":
            m_ssot = re.search(r"([a-zA-Z0-9_\-]+\.md)\b", content[:500])
            if m_ssot:
                return f"auto:artifact:{m_ssot.group(1).lower()}:{topic_group}"
        return None

    @staticmethod
    def _parse_iso_epoch(iso_str: str) -> float | None:
        if not iso_str:
            return None
        try:
            s = iso_str.replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            return None

    @classmethod
    def _detect_duplicate_reason(
        cls,
        new_rec: SharedMemoryRecord,
        old_rec: SharedMemoryRecord,
    ) -> str | None:
        """3-layer root-cause deduplication gate (never touches canonical or short synthetic records)."""
        if old_rec.record_id == new_rec.record_id:
            return "exact_sha256"
        if old_rec.trust_tier == MemoryTrustTier.CANONICAL_CORE:
            return None
        if old_rec.superseded_by:
            return None
        if old_rec.topic_group != new_rec.topic_group:
            return None

        # Layer 1: Explicit or auto-extracted logical dedupe_key match
        new_key = new_rec.dedupe_key or cls.extract_auto_dedupe_key(new_rec.content, new_rec.topic_group)
        old_key = old_rec.dedupe_key or cls.extract_auto_dedupe_key(old_rec.content, old_rec.topic_group)
        if new_key and old_key and new_key == old_key:
            return f"dedupe_key:{new_key}"

        # Layer 2: Substantial-prose near-duplicate consolidation (immune to short synthetic test strings)
        if len(new_rec.content) < 120 or len(old_rec.content) < 120:
            return None
        t_new = set(_extract_query_tokens(new_rec.content))
        t_old = set(_extract_query_tokens(old_rec.content))
        min_toks = min(len(t_new), len(t_old))
        if min_toks < 15:
            return None

        inter = len(t_new & t_old)
        union = len(t_new | t_old)
        jacc = (inter / union) if union else 0.0
        cont = (inter / min_toks) if min_toks else 0.0
        tag_ov = len(set(new_rec.module_tags) & set(old_rec.module_tags))

        t1 = cls._parse_iso_epoch(new_rec.updated_at_iso or new_rec.created_at_iso)
        t0 = cls._parse_iso_epoch(old_rec.updated_at_iso or old_rec.created_at_iso)
        age_hours = abs(t1 - t0) / 3600.0 if (t1 is not None and t0 is not None) else 9999.0

        # Rapid iterative draft consolidation (<= 24h in same topic_group, calibrated on real 11/17 & 11/30 duplicates)
        if age_hours <= 24.0 and inter >= 12 and (cont >= 0.20 or jacc >= 0.14):
            if new_rec.topic_group == "handoff_digest" or tag_ov >= 1 or cont >= 0.30:
                return f"iterative_24h:inter={inter},cont={cont:.2f},jacc={jacc:.2f}"

        # Same-session handoff progression (<= 12h, same platform + overlapping module tag + >= 7 shared technical tokens)
        if (
            new_rec.topic_group == "handoff_digest"
            and age_hours <= 12.0
            and new_rec.source_platform == old_rec.source_platform
            and tag_ov >= 1
            and inter >= 7
            and cont >= 0.10
        ):
            return f"handoff_progression_12h:inter={inter},cont={cont:.2f},tags={tag_ov}"

        # Long-horizon strong near-duplicate consolidation
        if inter >= 20 and (jacc >= 0.38 or cont >= 0.55):
            return f"near_dup:inter={inter},cont={cont:.2f},jacc={jacc:.2f}"

        return None

    def add_memory(
        self,
        content: str,
        topic_group: str = "decisions",
        source_platform: str | MemorySourcePlatform | None = None,
        trust_tier: str | None = None,
        module_tags: list[str] | None = None,
        dedupe_key: str | None = None,
        consolidate: bool = True,
    ) -> SharedMemoryRecord:
        rec, _ = self.add_memory_with_receipt(
            content=content,
            topic_group=topic_group,
            source_platform=source_platform,
            trust_tier=trust_tier,
            module_tags=module_tags,
            dedupe_key=dedupe_key,
            consolidate=consolidate,
        )
        return rec

    def add_memory_with_receipt(
        self,
        content: str,
        topic_group: str = "decisions",
        source_platform: str | MemorySourcePlatform | None = None,
        trust_tier: str | None = None,
        module_tags: list[str] | None = None,
        dedupe_key: str | None = None,
        consolidate: bool = True,
    ) -> tuple[SharedMemoryRecord, list[dict[str, str]]]:
        if content is None or not isinstance(content, str) or not content.strip():
            raise ValueError("Memory content must be a non-empty string")
        clean_content = content.strip()
        if len(clean_content) > MAX_RECORD_CHARS:
            raise ValueError(
                f"Memory content length {len(clean_content)} exceeds safe bound {MAX_RECORD_CHARS} chars"
            )
        if topic_group not in TOPIC_GROUPS:
            topic_group = "decisions"
        plat = self.validate_platform(source_platform)

        if trust_tier:
            tier = MemoryTrustTier(trust_tier)
        else:
            tier = (
                MemoryTrustTier.CURATED_VERIFIED
                if plat in (MemorySourcePlatform.ANTIGRAVITY, MemorySourcePlatform.USER_EXPLICIT)
                else MemoryTrustTier.PROVISIONAL_UNVERIFIED
            )

        clean_dedupe_key = (
            dedupe_key.strip()[:120]
            if isinstance(dedupe_key, str) and dedupe_key.strip()
            else self.extract_auto_dedupe_key(clean_content, topic_group)
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        sha = hashlib.sha256(clean_content.encode("utf-8")).hexdigest()
        rec = SharedMemoryRecord(
            record_id=f"mem-{sha[:12]}",
            topic_group=topic_group,
            source_platform=plat,
            trust_tier=tier,
            module_tags=tuple(str(t).strip() for t in (module_tags or ()) if str(t).strip()),
            content=clean_content,
            content_sha256=sha,
            created_at_iso=now_iso,
            updated_at_iso=now_iso,
            superseded_by=None,
            dedupe_key=clean_dedupe_key,
        )
        replaced: list[dict[str, str]] = []
        with _hot_buffer_lock(self.hot_dir):
            existing = self.load_records()
            kept: list[SharedMemoryRecord] = []
            inherited_key = rec.dedupe_key
            for old in existing:
                if old.record_id == rec.record_id:
                    continue
                if consolidate:
                    reason = self._detect_duplicate_reason(rec, old)
                    if reason is not None:
                        replaced.append({"record_id": old.record_id, "reason": reason})
                        if inherited_key is None and old.dedupe_key:
                            inherited_key = old.dedupe_key
                        continue
                kept.append(old)
            if inherited_key != rec.dedupe_key:
                rec = dataclasses.replace(rec, dedupe_key=inherited_key)
            kept.append(rec)
            self.save_records(kept)
        if replaced:
            _delete_vectors(self.hot_dir / "vectors.sqlite", [item["record_id"] for item in replaced])
        return rec, replaced

    def supersede_memory(
        self,
        old_record_id: str,
        new_content: str | None = None,
        topic_group: str | None = None,
        source_platform: str | MemorySourcePlatform | None = None,
        module_tags: list[str] | None = None,
        dedupe_key: str | None = None,
        hard_delete: bool = False,
        allow_canonical: bool = False,
    ) -> dict[str, Any]:
        """Supersede or hard-delete an obsolete/duplicate memory record and purge its stale vector."""
        target_id = (old_record_id or "").strip()
        if not target_id:
            raise ValueError("old_record_id must be a non-empty string")
        new_rec: SharedMemoryRecord | None = None
        removed_ids: list[str] = []
        with _hot_buffer_lock(self.hot_dir):
            records = self.load_records()
            found = next((r for r in records if r.record_id == target_id), None)
            if found is None:
                raise ValueError(f"Record '{target_id}' not found")
            if found.trust_tier == MemoryTrustTier.CANONICAL_CORE and not allow_canonical:
                raise ValueError(f"Refusing to modify canonical record '{target_id}' without allow_canonical=True")

            now_iso = datetime.now(timezone.utc).isoformat()
            if new_content is not None and str(new_content).strip():
                clean_content = str(new_content).strip()
                if len(clean_content) > MAX_RECORD_CHARS:
                    raise ValueError(
                        f"Memory content length {len(clean_content)} exceeds safe bound {MAX_RECORD_CHARS} chars"
                    )
                plat = self.validate_platform(source_platform or found.source_platform)
                grp = topic_group if (topic_group in TOPIC_GROUPS) else found.topic_group
                tags = (
                    tuple(str(t).strip() for t in module_tags if str(t).strip())
                    if module_tags is not None
                    else found.module_tags
                )
                dkey = (
                    dedupe_key.strip()[:120]
                    if isinstance(dedupe_key, str) and dedupe_key.strip()
                    else (found.dedupe_key or self.extract_auto_dedupe_key(clean_content, grp))
                )
                sha = hashlib.sha256(clean_content.encode("utf-8")).hexdigest()
                new_rec = SharedMemoryRecord(
                    record_id=f"mem-{sha[:12]}",
                    topic_group=grp,
                    source_platform=plat,
                    trust_tier=(
                        MemoryTrustTier.CURATED_VERIFIED
                        if plat in (MemorySourcePlatform.ANTIGRAVITY, MemorySourcePlatform.USER_EXPLICIT)
                        else MemoryTrustTier.PROVISIONAL_UNVERIFIED
                    ),
                    module_tags=tags,
                    content=clean_content,
                    content_sha256=sha,
                    created_at_iso=now_iso,
                    updated_at_iso=now_iso,
                    superseded_by=None,
                    dedupe_key=dkey,
                )

            updated: list[SharedMemoryRecord] = []
            for r in records:
                if new_rec is not None and r.record_id == new_rec.record_id and r.record_id != target_id:
                    continue
                if r.record_id == target_id:
                    removed_ids.append(target_id)
                    if hard_delete:
                        continue
                    updated.append(
                        dataclasses.replace(
                            r,
                            trust_tier=MemoryTrustTier.SUPERSEDED_ARCHIVED,
                            superseded_by=new_rec.record_id if new_rec is not None else "deleted:manual",
                            updated_at_iso=now_iso,
                        )
                    )
                else:
                    updated.append(r)
            if new_rec is not None:
                updated.append(new_rec)
            self.save_records(updated)

        if removed_ids:
            _delete_vectors(self.hot_dir / "vectors.sqlite", removed_ids)
        return {
            "status": "deleted" if (hard_delete and new_rec is None) else "superseded",
            "old_record_id": target_id,
            "hard_deleted": bool(hard_delete),
            "new_record": dataclasses.asdict(new_rec) if new_rec is not None else None,
        }

    def sync_wsl_local_mirror_only(self) -> int:
        """Immediately update local NVMe WSL2 Ext4 mirror without touching Synology NAS (0 NAS wear)."""
        with _hot_buffer_lock(self.hot_dir):
            try:
                self.wsl_dir.mkdir(parents=True, exist_ok=True)
            except Exception:
                return 0
            records = self.load_records()
            by_topic: dict[str, list[SharedMemoryRecord]] = {t: [] for t in TOPIC_GROUPS}
            for r in records:
                if r.trust_tier in (MemoryTrustTier.SUPERSEDED_ARCHIVED, MemoryTrustTier.QUARANTINED_TOXIC):
                    continue
                if r.superseded_by:
                    continue
                grp = r.topic_group if r.topic_group in by_topic else "decisions"
                by_topic[grp].append(r)

            state = self._load_state()
            wsl_hashes: dict[str, str] = dict(state.get("wsl_hashes") or {})
            written = 0
            for topic, items in by_topic.items():
                body_bytes = self._render_topic_markdown(topic, items)
                body_sha = hashlib.sha256(body_bytes).hexdigest()
                wsl_file = self.wsl_dir / f"{topic}.md"
                if wsl_hashes.get(topic) == body_sha and wsl_file.exists():
                    continue
                try:
                    _atomic_write(wsl_file, body_bytes)
                    wsl_hashes[topic] = body_sha
                    written += 1
                except Exception:
                    pass
            if written > 0:
                state["wsl_hashes"] = wsl_hashes
                self._save_state(state)
            return written

    @staticmethod
    def _render_topic_markdown(topic: str, items: list[SharedMemoryRecord]) -> bytes:
        md_lines = [
            f"# OpenMyMemo Shared Memory Mirror — {topic.upper()}",
            "",
            "> Auto-coalesced from local NVMe hot buffer (`<= 6` files Synology anti-wear protocol).",
            "> Authority Tier: `Tier 3 (Shared Memory)` — subordinate to `Tier 1 (Code & Master Map)` and `Tier 2 (Task Handoff)`.",
            "",
        ]
        for item in reversed(items):
            tags_str = ", ".join(item.module_tags) if item.module_tags else "global"
            entry_block = f"## [{item.record_id}] ({item.source_platform.value} | {item.trust_tier.value} | {tags_str})\n{item.content}\n"
            prospective = "\n".join(md_lines) + entry_block + "\n"
            if len(prospective.encode("utf-8")) > MAX_TOPIC_FILE_BYTES:
                continue
            md_lines.append(entry_block)
        return ("\n".join(md_lines) + "\n").encode("utf-8")

    def _load_state(self) -> dict[str, Any]:
        if self.state_file.exists():
            try:
                return json.loads(self.state_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"last_sync_epoch": 0.0, "topic_hashes": {}}

    def _save_state(self, state: dict[str, Any]) -> None:
        _atomic_write(self.state_file, json.dumps(state, indent=2).encode("utf-8"))

    def sync_if_eligible(
        self,
        reason: MirrorSyncReason = MirrorSyncReason.DEBOUNCED_TIMER,
        force: bool = False,
    ) -> CoarseMirrorReceipt:
        allowed, _host_reason = _is_sovereign_mirror_writer(self.mirror_dir)
        if not allowed:
            return CoarseMirrorReceipt(
                reason=reason,
                hot_source_dir=str(self.hot_dir),
                synology_mirror_dir=str(self.mirror_dir),
                wsl_ext4_corpus_dir=str(self.wsl_dir),
                topic_files_written=0,
                skipped_unchanged=len(TOPIC_GROUPS),
                debounce_blocked=True,
            )
        with _hot_buffer_lock(self.hot_dir):
            state = self._load_state()
            now = time.time()
            last_sync = float(state.get("last_sync_epoch") or 0.0)

            if not force and (now - last_sync) < DEBOUNCE_SECONDS:
                return CoarseMirrorReceipt(
                    reason=reason,
                    hot_source_dir=str(self.hot_dir),
                    synology_mirror_dir=str(self.mirror_dir),
                    wsl_ext4_corpus_dir=str(self.wsl_dir),
                    topic_files_written=0,
                    skipped_unchanged=len(TOPIC_GROUPS),
                    debounce_blocked=True,
                )

            records = self.load_records()
            by_topic: dict[str, list[SharedMemoryRecord]] = {t: [] for t in TOPIC_GROUPS}
            for r in records:
                if r.trust_tier in (MemoryTrustTier.SUPERSEDED_ARCHIVED, MemoryTrustTier.QUARANTINED_TOXIC):
                    continue
                if r.superseded_by:
                    continue
                grp = r.topic_group if r.topic_group in by_topic else "decisions"
                by_topic[grp].append(r)

            if len(by_topic) > 6:
                raise NasSyncStormGuardError(f"Topic count {len(by_topic)} exceeds hard cap 6")

            self.mirror_dir.mkdir(parents=True, exist_ok=True)
            try:
                self.wsl_dir.mkdir(parents=True, exist_ok=True)
                wsl_available = True
            except Exception:
                wsl_available = False

            topic_hashes: dict[str, str] = dict(state.get("topic_hashes") or {})
            wsl_hashes: dict[str, str] = dict(state.get("wsl_hashes") or {})
            written = 0
            skipped = 0

            for topic, items in by_topic.items():
                body_bytes = self._render_topic_markdown(topic, items)
                body_sha = hashlib.sha256(body_bytes).hexdigest()

                mirror_file = self.mirror_dir / f"{topic}.md"
                wsl_file = self.wsl_dir / f"{topic}.md"

                mirror_up_to_date = topic_hashes.get(topic) == body_sha and mirror_file.exists()
                wsl_up_to_date = (not wsl_available) or (wsl_hashes.get(topic) == body_sha and wsl_file.exists())

                if mirror_up_to_date and wsl_up_to_date:
                    skipped += 1
                    continue

                if not mirror_up_to_date:
                    _atomic_write(mirror_file, body_bytes)
                    topic_hashes[topic] = body_sha

                if wsl_available and not wsl_up_to_date:
                    try:
                        _atomic_write(wsl_file, body_bytes)
                        wsl_hashes[topic] = body_sha
                    except Exception:
                        pass
                written += 1

            state["last_sync_epoch"] = now
            state["topic_hashes"] = topic_hashes
            state["wsl_hashes"] = wsl_hashes
            self._save_state(state)

            return CoarseMirrorReceipt(
                reason=reason,
                hot_source_dir=str(self.hot_dir),
                synology_mirror_dir=str(self.mirror_dir),
                wsl_ext4_corpus_dir=str(self.wsl_dir),
                topic_files_written=written,
                skipped_unchanged=skipped,
                debounce_blocked=False,
            )


def _configure_utf8_stdio() -> None:
    """Force UTF-8 on stdio streams so CJK JSON-RPC/CLI payloads never fail under Windows cp950."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _extract_query_tokens(query: str) -> list[str]:
    """Tokenize mixed CJK/ASCII queries into ASCII words and CJK bigrams for natural-language recall."""
    q = query.strip().lower()
    if not q:
        return []
    tokens: list[str] = []
    for word in re.findall(r"[a-z0-9_.\-]+", q):
        if len(word) >= 2 or len(q) <= 3:
            tokens.append(word)
    for chunk in re.findall(r"[\u4e00-\u9fff]+", q):
        cleaned_subchunks = re.split(r"[的是嗎呢啊了與和及在]", chunk)
        for sub in cleaned_subchunks:
            if not sub:
                continue
            if len(sub) == 1:
                tokens.append(sub)
            else:
                for idx in range(len(sub) - 1):
                    tokens.append(sub[idx : idx + 2])
    if not tokens:
        tokens.append(q)
    # Preserve order while deduplicating
    return list(dict.fromkeys(tokens))


DEFAULT_EMBED_MODEL = "qwen3-embedding:0.6b"
DEFAULT_OLLAMA_EMBED_URL = "http://127.0.0.1:11434/api/embed"
DEFAULT_RERANK_URL = "http://127.0.0.1:18898/rerank"


def _embed_texts_cpu(
    texts: list[str],
    model: str = DEFAULT_EMBED_MODEL,
    timeout_sec: float = 3.0,
) -> list[list[float]] | None:
    """Compute 0-VRAM CPU embeddings via local Ollama; returns None on offline/timeout fallback."""
    if not texts or os.environ.get("OPENMYMEMO_DISABLE_SEMANTIC") == "1":
        return None
    embed_url = os.environ.get("OPENMYMEMO_EMBED_URL", DEFAULT_OLLAMA_EMBED_URL)
    payload = json.dumps(
        {
            "model": model,
            "input": texts,
            "options": {"num_gpu": 0},
            "keep_alive": -1,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        embed_url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        embs = data.get("embeddings")
        if isinstance(embs, list) and len(embs) == len(texts):
            return [[float(x) for x in vec] for vec in embs]
    except Exception:
        return None
    return None


def _rerank_texts_cpu(
    query: str,
    texts: list[str],
    timeout_sec: float = 1.5,
) -> dict[int, float] | None:
    """Refine candidate ranking using local 0-VRAM Cross-Encoder (:18898/rerank); returns None if offline."""
    if not query or not texts or os.environ.get("OPENMYMEMO_DISABLE_SEMANTIC") == "1":
        return None
    rerank_url = os.environ.get("OPENMYMEMO_RERANK_URL", DEFAULT_RERANK_URL)
    payload = json.dumps({"query": query, "texts": texts, "truncate": True}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        rerank_url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            items = json.loads(resp.read().decode("utf-8"))
        if isinstance(items, list):
            return {int(item["index"]): float(item["score"]) for item in items if "index" in item and "score" in item}
    except Exception:
        return None
    return None


def _cosine_sim(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na) * math.sqrt(nb)
    return (dot / denom) if denom > 0.0 else 0.0


def _delete_vectors(vector_db_path: Path, record_ids: list[str]) -> int:
    """Remove deleted or superseded record vectors from local NVMe SQLite cache."""
    clean_ids = [str(r).strip() for r in record_ids if str(r).strip()]
    if not clean_ids or not vector_db_path.exists():
        return 0
    conn = sqlite3.connect(str(vector_db_path), timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout=5000;")
        placeholders = ",".join("?" for _ in clean_ids)
        cur = conn.execute(f"DELETE FROM record_vectors WHERE record_id IN ({placeholders})", clean_ids)
        conn.commit()
        return int(cur.rowcount or 0)
    except Exception:
        return 0
    finally:
        conn.close()


def _prune_orphan_vectors(active_records: list[SharedMemoryRecord], vector_db_path: Path) -> int:
    """Delete vectors in SQLite that no longer belong to any active record."""
    if not vector_db_path.exists():
        return 0
    active_ids = {r.record_id for r in active_records if not r.superseded_by}
    conn = sqlite3.connect(str(vector_db_path), timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout=5000;")
        rows = conn.execute("SELECT DISTINCT record_id FROM record_vectors").fetchall()
        orphans = [r[0] for r in rows if r[0] not in active_ids]
        if not orphans:
            return 0
        placeholders = ",".join("?" for _ in orphans)
        cur = conn.execute(f"DELETE FROM record_vectors WHERE record_id IN ({placeholders})", orphans)
        conn.commit()
        return int(cur.rowcount or 0)
    except Exception:
        return 0
    finally:
        conn.close()


class _BackgroundMemoryMaintainer:
    """Single coalescing daemon worker: incrementally embeds new records & syncs mirrors without blocking MCP."""

    def __init__(self, syncer: MatrixCoarseMirrorSyncer) -> None:
        self._syncer = syncer
        self._wake = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._stop = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(
                target=self._loop,
                name="openmymemo-bg-maintainer",
                daemon=True,
            )
            self._thread.start()

    def trigger(self) -> None:
        if os.environ.get("OPENMYMEMO_DISABLE_BG_WORKER") == "1":
            return
        self._idle.clear()
        self._ensure_started()
        self._wake.set()

    def wait_idle(self, timeout: float = 15.0) -> bool:
        return self._idle.wait(timeout=timeout)

    def _loop(self) -> None:
        while not self._stop:
            self._wake.wait(timeout=30.0)
            if self._stop:
                break
            if not self._wake.is_set():
                continue
            self._wake.clear()
            try:
                active = [
                    r
                    for r in self._syncer.load_records()
                    if not r.superseded_by
                    and r.trust_tier not in (MemoryTrustTier.SUPERSEDED_ARCHIVED, MemoryTrustTier.QUARANTINED_TOXIC)
                ]
                vec_db = self._syncer.hot_dir / "vectors.sqlite"
                _prune_orphan_vectors(active, vec_db)
                _ensure_vectors_cached(active, vec_db)
                # Instant local NVMe WSL2 mirror update (zero Synology NAS wear)
                self._syncer.sync_wsl_local_mirror_only()
                # Debounced (15m) + Sovereign-guarded Synology coarse mirror update
                self._syncer.sync_if_eligible(reason=MirrorSyncReason.TASK_LIFECYCLE, force=False)
            except Exception:
                pass
            finally:
                if not self._wake.is_set():
                    self._idle.set()


def _ensure_vectors_cached(
    records: list[SharedMemoryRecord],
    vector_db_path: Path,
    model: str = DEFAULT_EMBED_MODEL,
) -> dict[str, list[float]]:
    """Incrementally cache 0-VRAM record embeddings on local NVMe SQLite (never written to NAS)."""
    cached: dict[str, list[float]] = {}
    if not records or os.environ.get("OPENMYMEMO_DISABLE_SEMANTIC") == "1":
        return cached
    vector_db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(vector_db_path), timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS record_vectors (
                record_id TEXT NOT NULL,
                model TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                dim INTEGER NOT NULL,
                vec_json TEXT NOT NULL,
                updated_at_iso TEXT NOT NULL,
                PRIMARY KEY (record_id, model)
            )
            """
        )
        rows = conn.execute(
            "SELECT record_id, content_sha256, vec_json FROM record_vectors WHERE model = ?",
            (model,),
        ).fetchall()
        by_id = {rid: (sha, vjson) for rid, sha, vjson in rows}

        missing: list[SharedMemoryRecord] = []
        for r in records:
            hit = by_id.get(r.record_id)
            if hit and hit[0] == r.content_sha256:
                try:
                    cached[r.record_id] = [float(x) for x in json.loads(hit[1])]
                    continue
                except Exception:
                    pass
            missing.append(r)

        if missing:
            for start in range(0, len(missing), 8):
                chunk = missing[start : start + 8]
                batch_texts = [f"[{r.topic_group}] {r.content} ({', '.join(r.module_tags)})" for r in chunk]
                embs = _embed_texts_cpu(batch_texts, model=model, timeout_sec=15.0)
                if not embs:
                    break
                now_iso = datetime.now(timezone.utc).isoformat()
                for rec, vec in zip(chunk, embs):
                    cached[rec.record_id] = vec
                    conn.execute(
                        """
                        INSERT INTO record_vectors (record_id, model, content_sha256, dim, vec_json, updated_at_iso)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(record_id, model) DO UPDATE SET
                            content_sha256 = excluded.content_sha256,
                            dim = excluded.dim,
                            vec_json = excluded.vec_json,
                            updated_at_iso = excluded.updated_at_iso
                        """,
                        (rec.record_id, model, rec.content_sha256, len(vec), json.dumps(vec), now_iso),
                    )
                conn.commit()
    except Exception:
        return cached
    finally:
        conn.close()
    return cached


def _search_records(
    records: list[SharedMemoryRecord],
    query: str,
    limit: int = 10,
    vector_db_path: Path | None = None,
) -> list[SharedMemoryRecord]:
    """Hybrid 0-VRAM search combining CJK-bigram/ASCII lexical match, CPU Ollama vectors, and :18898 rerank."""
    active = [r for r in records if not r.superseded_by]
    q = query.strip().lower()
    if not q:
        return active[: max(1, limit)]

    tokens = _extract_query_tokens(q)
    rec_vecs: dict[str, list[float]] = {}
    q_vec: list[float] | None = None
    if vector_db_path is not None and os.environ.get("OPENMYMEMO_DISABLE_SEMANTIC") != "1":
        q_embs = _embed_texts_cpu([query.strip()], timeout_sec=5.0)
        if q_embs:
            q_vec = q_embs[0]
            rec_vecs = _ensure_vectors_cached(active, vector_db_path)

    prelim: list[tuple[float, float, float, int, bool, SharedMemoryRecord]] = []
    for rec in active:
        haystack = " ".join(
            [
                rec.content,
                " ".join(rec.module_tags),
                rec.topic_group,
                rec.record_id,
                rec.source_platform,
            ]
        ).lower()
        exact_hit = q in haystack
        matched = sum(1 for tok in tokens if tok in haystack) if tokens else 0
        coverage = (matched / len(tokens)) if tokens else 0.0
        lex_ok = exact_hit or (matched > 0 and (len(tokens) < 2 or coverage >= 0.25 or matched >= 2))

        vec_sim = 0.0
        if q_vec is not None and rec.record_id in rec_vecs:
            vec_sim = max(0.0, _cosine_sim(q_vec, rec_vecs[rec.record_id]))

        if not lex_ok and vec_sim < 0.35:
            continue

        canonical_bonus = 0.08 if rec.trust_tier == "canonical" else 0.0
        exact_bonus = 0.35 if exact_hit else 0.0
        lex_norm = min(1.0, (0.7 * coverage) + (0.06 * matched)) if lex_ok else 0.0
        if q_vec is not None:
            pre_score = (0.65 * vec_sim) + (0.35 * lex_norm) + exact_bonus + canonical_bonus
        else:
            pre_score = lex_norm + exact_bonus + canonical_bonus
        prelim.append((pre_score, vec_sim, lex_norm, matched, exact_hit, rec))

    prelim.sort(key=lambda item: (item[0], item[3], item[5].created_at_iso), reverse=True)
    if not prelim:
        return []

    rerank_scores: dict[int, float] | None = None
    top_pool = prelim[: min(12, len(prelim))]
    if len(top_pool) > 1 or (len(top_pool) == 1 and not top_pool[0][4]):
        rerank_scores = _rerank_texts_cpu(query.strip(), [item[5].content for item in top_pool])

    final_ranked: list[tuple[float, int, str, SharedMemoryRecord]] = []
    for idx, (pre_score, vec_sim, lex_norm, matched, exact_hit, rec) in enumerate(top_pool):
        if rerank_scores is not None and idx in rerank_scores:
            rr = max(0.0, min(1.0, rerank_scores[idx]))
            # Calibrated hybrid gate: require Cross-Encoder >= 0.12 when no lexical tokens matched
            if not exact_hit and matched == 0 and vec_sim < 0.50 and rr < 0.12:
                continue
            canonical_bonus = 0.06 if rec.trust_tier == "canonical" else 0.0
            exact_bonus = 0.30 if exact_hit else 0.0
            final_score = (0.45 * rr) + (0.35 * vec_sim) + (0.20 * lex_norm) + exact_bonus + canonical_bonus
        else:
            if not exact_hit and matched == 0 and vec_sim < 0.43:
                continue
            final_score = pre_score
        final_ranked.append((final_score, matched, rec.created_at_iso, rec))

    final_ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return [item[3] for item in final_ranked[: max(1, limit)]]


def _resolve_briefing_paths() -> tuple[Path, Path]:
    if os.name == "nt":
        return (
            Path(r"./vault"),
            Path(r"./vault"),
        )
    return (
        Path("./vault"),
        Path("./vault"),
    )


def _read_active_kanban(kanban_path: Path, limit: int = 8) -> list[dict[str, str]]:
    if not kanban_path.exists():
        return []
    try:
        lines = kanban_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    section = ""
    tasks: list[dict[str, str]] = []
    for raw in lines:
        s = raw.strip()
        if s.startswith("## "):
            if "In Progress" in s:
                section = "in_progress"
            elif "Todo" in s:
                section = "todo"
            else:
                section = ""
            continue
        if section in ("in_progress", "todo") and s.startswith("- ["):
            tasks.append({"status": section, "summary": s[:240]})
            if len(tasks) >= limit:
                break
    return tasks


def _read_recent_handoffs(handoff_dir: Path, limit: int = 5) -> list[dict[str, str]]:
    if not handoff_dir.exists() or not handoff_dir.is_dir():
        return []
    try:
        candidates = sorted(
            [p for p in handoff_dir.glob("*.md") if p.is_file()],
            key=lambda p: (1 if p.name.startswith("handoff_task_") else 0, p.stat().st_mtime),
            reverse=True,
        )
    except OSError:
        return []
    out: list[dict[str, str]] = []
    for p in candidates[:limit]:
        try:
            st = p.stat()
            txt = p.read_text(encoding="utf-8", errors="replace").strip()
            snippet = " | ".join(ln.strip() for ln in txt.splitlines() if ln.strip())[:360]
            out.append(
                {
                    "file": p.name,
                    "path": str(p),
                    "updated_at_iso": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                    "preview": snippet,
                }
            )
        except OSError:
            continue
    return out


def _read_recent_omo_artifacts(workspace_root: str | None) -> dict[str, Any]:
    if not workspace_root:
        return {}
    ws = Path(workspace_root)
    omo_dir = ws / ".omo"
    if not omo_dir.exists() or not omo_dir.is_dir():
        return {}
    info: dict[str, Any] = {"workspace": str(ws), "plans": [], "notepads": []}
    boulder = omo_dir / "boulder.json"
    if boulder.exists():
        try:
            info["boulder"] = boulder.read_text(encoding="utf-8", errors="replace")[:500]
        except OSError:
            pass
    for sub, key in (("plans", "plans"), ("notepads", "notepads")):
        sub_dir = omo_dir / sub
        if sub_dir.is_dir():
            files = sorted(
                [p for p in sub_dir.glob("*.md") if p.is_file()],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:5]
            info[key] = [
                {
                    "name": p.name,
                    "updated_at_iso": datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).isoformat(),
                }
                for p in files
            ]
    return info


def _smart_truncate(text: str, max_chars: int = 280) -> str:
    """Truncate text cleanly at sentence/clause/word boundary without slicing URLs or file paths."""
    clean = re.sub(r"\s+", " ", (text or "").strip())
    if len(clean) <= max_chars:
        return clean
    cut = clean[:max_chars]
    # Avoid cutting inside an http(s)://, smb://, file://, or Windows path token
    last_space = cut.rfind(" ")
    tail_token = cut[last_space + 1 :] if last_space != -1 else cut
    if any(p in tail_token for p in ("://", ":\\", ":/")) and last_space > int(max_chars * 0.5):
        cut = cut[:last_space]
    # Prefer cutting at sentence / clause boundary in the latter 35% of the window
    min_pos = int(max_chars * 0.62)
    best = -1
    for sep in ("。", "；", "！", "\n", ". ", "; ", "、", "，", " "):
        idx = cut.rfind(sep)
        if idx >= min_pos:
            end_idx = idx + (1 if sep in ("。", "；", "！") else 0)
            if end_idx > best:
                best = end_idx
    if best >= min_pos:
        cut = cut[:best].rstrip(" ，、;:")
    return cut.rstrip() + " …"


def build_briefing(
    syncer: MatrixCoarseMirrorSyncer,
    limit: int = 6,
    workspace_root: str | None = None,
) -> dict[str, Any]:
    """Build a zero-keyword startup & cross-platform handoff context briefing (<6KB, 0-VRAM)."""
    cap = max(1, min(int(limit or 6), 12))
    active = [
        r
        for r in syncer.load_records()
        if not r.superseded_by
        and r.trust_tier not in (MemoryTrustTier.SUPERSEDED_ARCHIVED, MemoryTrustTier.QUARANTINED_TOXIC)
    ]
    active.sort(key=lambda r: (r.updated_at_iso or r.created_at_iso, r.created_at_iso), reverse=True)

    pinned_handoffs = [r for r in active if r.topic_group == "handoff_digest"][:2]
    seen_ids = {r.record_id for r in pinned_handoffs}
    selected = list(pinned_handoffs)
    for rec in active:
        if len(selected) >= cap:
            break
        if rec.record_id not in seen_ids:
            selected.append(rec)
            seen_ids.add(rec.record_id)
    selected.sort(key=lambda r: (r.updated_at_iso or r.created_at_iso, r.created_at_iso), reverse=True)

    kanban_path, handoff_dir = _resolve_briefing_paths()
    payload: dict[str, Any] = {
        "generated_at_iso": datetime.now(timezone.utc).isoformat(),
        "total_active_memories": len(active),
        "recent_memories": [
            {
                "record_id": r.record_id,
                "topic_group": r.topic_group,
                "source_platform": r.source_platform.value if isinstance(r.source_platform, MemorySourcePlatform) else str(r.source_platform),
                "trust_tier": r.trust_tier.value if isinstance(r.trust_tier, MemoryTrustTier) else str(r.trust_tier),
                "module_tags": list(r.module_tags),
                "dedupe_key": r.dedupe_key,
                "updated_at_iso": r.updated_at_iso or r.created_at_iso,
                "content": _smart_truncate(r.content, max_chars=280),
            }
            for r in selected
        ],
        "active_tasks": _read_active_kanban(kanban_path, limit=6),
        "recent_handoffs": _read_recent_handoffs(handoff_dir, limit=3),
        "workspace_omo": _read_recent_omo_artifacts(workspace_root),
    }
    # Enforce hard < 6000 byte output budget so tool output never overflows to disk
    while len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > 5900 and len(payload["recent_memories"]) > 2:
        payload["recent_memories"].pop()
    return payload


def run_mcp_stdio(syncer: MatrixCoarseMirrorSyncer) -> int:
    """Standard JSON-RPC 2.0 MCP Server over stdio for OpenCode & Antigravity."""
    _configure_utf8_stdio()
    try:
        platform_enum = MatrixCoarseMirrorSyncer.validate_platform(os.environ.get("OPENMYMEMO_PLATFORM"))
    except ValueError as exc:
        sys.stderr.write(f"OpenMyMemo MCP startup rejected: OPENMYMEMO_PLATFORM error: {exc}\n")
        sys.stderr.flush()
        return 2
    platform_env = platform_enum.value
    bg_maintainer = _BackgroundMemoryMaintainer(syncer)
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if not isinstance(req, dict):
                raise ValueError("JSON-RPC request must be an object")
        except Exception as exc:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        req_id = req.get("id")
        method = str(req.get("method") or "")
        raw_params = req.get("params")
        params = raw_params if isinstance(raw_params, dict) else {}

        try:
            if method == "initialize":
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "openmymemo", "version": "4.0.0"},
                        "instructions": (
                            "Call `openmymemo_briefing` proactively on Turn 1 whenever the user refers to recent work, "
                            "continuation ('繼續/剛剛/之前/昨天/接手/規劃/研究'), or cross-platform handoffs, WITHOUT waiting for the user "
                            "to name any tool. Record cross-platform decisions/lessons/handoffs via `openmymemo_remember` with a stable "
                            "`dedupe_key` (e.g. 'task:183', 'module:29') so iterative drafts replace cleanly instead of duplicating; "
                            "use `openmymemo_supersede` to replace or hard-delete obsolete memories."
                        ),
                    },
                }
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            elif method == "notifications/initialized":
                continue
            elif method == "tools/list":
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "openmymemo_briefing",
                                "description": (
                                    "Zero-keyword startup & cross-platform handoff briefing (<50ms, 0-VRAM). "
                                    "Returns latest OpenMyMemo memories, active Matrix Kanban tasks, per-task handoff cards, "
                                    "and .omo plans. Call proactively when user implies recent context or continuation."
                                ),
                                "annotations": {
                                    "readOnlyHint": True,
                                    "destructiveHint": False,
                                    "idempotentHint": True,
                                    "openWorldHint": False,
                                },
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                                        "workspace_root": {"type": "string"},
                                    },
                                },
                            },
                            {
                                "name": "openmymemo_remember",
                                "description": (
                                    "Store a cross-platform memory in OpenMyMemo hot NVMe buffer with provenance tagging, "
                                    "automatic anti-duplication consolidation, and non-blocking background vectorization/sync."
                                ),
                                "annotations": {
                                    "readOnlyHint": False,
                                    "destructiveHint": False,
                                    "idempotentHint": False,
                                    "openWorldHint": False,
                                },
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "content": {"type": "string"},
                                        "topic_group": {"type": "string", "enum": list(TOPIC_GROUPS)},
                                        "module_tags": {"type": "array", "items": {"type": "string"}},
                                        "dedupe_key": {"type": "string", "description": "Optional stable logical key (e.g. 'task:183', 'module:29') to replace prior drafts in-place"},
                                        "consolidate": {"type": "boolean", "description": "Default true; auto-consolidate near-duplicate drafts in the same topic_group"},
                                    },
                                    "required": ["content"],
                                },
                            },
                            {
                                "name": "openmymemo_supersede",
                                "description": "Supersede or hard-delete an obsolete/duplicate memory record and purge its vector.",
                                "annotations": {
                                    "readOnlyHint": False,
                                    "destructiveHint": True,
                                    "idempotentHint": False,
                                    "openWorldHint": False,
                                },
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "old_record_id": {"type": "string"},
                                        "new_content": {"type": "string"},
                                        "topic_group": {"type": "string", "enum": list(TOPIC_GROUPS)},
                                        "module_tags": {"type": "array", "items": {"type": "string"}},
                                        "dedupe_key": {"type": "string"},
                                        "hard_delete": {"type": "boolean"},
                                        "allow_canonical": {"type": "boolean"},
                                    },
                                    "required": ["old_record_id"],
                                },
                            },
                            {
                                "name": "openmymemo_recall",
                                "description": "Search curated memories in OpenMyMemo hot buffer",
                                "annotations": {
                                    "readOnlyHint": True,
                                    "destructiveHint": False,
                                    "idempotentHint": True,
                                    "openWorldHint": False,
                                },
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"query": {"type": "string"}},
                                    "required": ["query"],
                                },
                            },
                        ]
                    },
                }
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            elif method == "tools/call":
                t_name = params.get("name")
                raw_args = params.get("arguments")
                t_args = raw_args if isinstance(raw_args, dict) else {}
                try:
                    if t_name == "openmymemo_briefing":
                        b_limit = int(t_args.get("limit") or 6)
                        ws_root = t_args.get("workspace_root")
                        out_text = json.dumps(
                            build_briefing(
                                syncer,
                                limit=b_limit,
                                workspace_root=str(ws_root) if ws_root else None,
                            ),
                            ensure_ascii=False,
                        )
                    elif t_name == "openmymemo_remember":
                        raw_tags = t_args.get("module_tags")
                        tags_list = list(raw_tags) if isinstance(raw_tags, list) else []
                        consolidate_flag = bool(t_args.get("consolidate", True))
                        rec, replaced = syncer.add_memory_with_receipt(
                            content=t_args.get("content"),  # type: ignore[arg-type]
                            topic_group=str(t_args.get("topic_group") or "decisions"),
                            source_platform=platform_env,
                            module_tags=tags_list,
                            dedupe_key=t_args.get("dedupe_key"),
                            consolidate=consolidate_flag,
                        )
                        bg_maintainer.trigger()
                        res_obj = dataclasses.asdict(rec)
                        if replaced:
                            res_obj["consolidated_replaced"] = replaced
                        out_text = json.dumps(res_obj, ensure_ascii=False)
                    elif t_name == "openmymemo_supersede":
                        raw_tags = t_args.get("module_tags")
                        tags_list = list(raw_tags) if isinstance(raw_tags, list) else None
                        res_obj = syncer.supersede_memory(
                            old_record_id=str(t_args.get("old_record_id") or ""),
                            new_content=t_args.get("new_content"),
                            topic_group=t_args.get("topic_group"),
                            source_platform=platform_env,
                            module_tags=tags_list,
                            dedupe_key=t_args.get("dedupe_key"),
                            hard_delete=bool(t_args.get("hard_delete", False)),
                            allow_canonical=bool(t_args.get("allow_canonical", False)),
                        )
                        bg_maintainer.trigger()
                        out_text = json.dumps(res_obj, ensure_ascii=False)
                    elif t_name == "openmymemo_recall":
                        q = str(t_args.get("query") or "").strip()
                        hits = [
                            dataclasses.asdict(r)
                            for r in _search_records(
                                syncer.load_records(),
                                q,
                                limit=10,
                                vector_db_path=syncer.hot_dir / "vectors.sqlite",
                            )
                        ]
                        out_text = json.dumps(hits, ensure_ascii=False)
                    else:
                        raise ValueError(f"Unknown tool {t_name}")
                    resp = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": out_text}]},
                    }
                except Exception as exc:
                    resp = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": str(exc)},
                    }
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            elif req_id is not None:
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}, ensure_ascii=False) + "\n")
                sys.stdout.flush()
        except Exception as exc:
            if req_id is not None:
                err_resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}}
                sys.stdout.write(json.dumps(err_resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    return 0


def serve_ui(syncer: MatrixCoarseMirrorSyncer, port: int = 8787) -> int:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            records = [dataclasses.asdict(r) for r in syncer.load_records()]
            if self.path.startswith("/health") or self.path.startswith("/api/memories"):
                raw = json.dumps({"status": "ok", "count": len(records), "memories": records}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            html = f"<html><head><meta charset='utf-8'><title>OpenMyMemo Audit UI</title></head><body><h1>OpenMyMemo Hot Buffer ({len(records)} records)</h1></body></html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


def main() -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Matrix OpenMyMemo Coarse Mirror Syncer & MCP Server")
    parser.add_argument("--force", action="store_true", help="Force sync bypassing 15m debounce timer")
    parser.add_argument(
        "--reason",
        default="debounced_timer",
        choices=[e.value for e in MirrorSyncReason],
        help="Sync trigger reason",
    )
    parser.add_argument("--mcp-stdio", action="store_true", help="Run as JSON-RPC 2.0 MCP Server over stdio")
    parser.add_argument("--serve-ui", action="store_true", help="Serve Web Audit UI on 127.0.0.1:8787")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--remember", default=None, help="Add a curated memory entry directly via CLI")
    parser.add_argument("--topic", default="decisions", choices=list(TOPIC_GROUPS), help="Topic group for --remember")
    parser.add_argument(
        "--platform",
        default=os.environ.get("OPENMYMEMO_PLATFORM"),
        help="Source platform for --remember (required unless OPENMYMEMO_PLATFORM is set)",
    )
    parser.add_argument("--tags", default="", help="Comma-separated module tags for --remember")
    parser.add_argument("--dedupe-key", default=None, help="Stable logical key to replace prior drafts in-place")
    parser.add_argument("--no-consolidate", action="store_true", help="Disable near-duplicate consolidation on --remember")
    parser.add_argument("--supersede", default=None, help="Record ID to supersede or hard-delete")
    parser.add_argument("--new-content", default=None, help="Optional replacement content for --supersede")
    parser.add_argument("--hard-delete", action="store_true", help="Permanently delete the old record on --supersede")
    parser.add_argument("--allow-canonical", action="store_true", help="Allow modifying canonical seed record on --supersede")
    parser.add_argument("--sync", action="store_true", help="Also force-sync coarse mirror after --remember/--supersede")
    parser.add_argument("--recall", default=None, help="Query curated OpenMyMemo memories via CLI")
    parser.add_argument("--limit", type=int, default=6, help="Max results for --recall / --briefing")
    parser.add_argument("--briefing", action="store_true", help="Print zero-keyword startup & handoff briefing JSON")
    parser.add_argument("--workspace", default=None, help="Optional workspace root to inspect .omo plans")
    args = parser.parse_args()

    syncer = MatrixCoarseMirrorSyncer()
    if args.mcp_stdio:
        return run_mcp_stdio(syncer)
    if args.serve_ui:
        return serve_ui(syncer, port=args.port)
    if args.briefing:
        print(json.dumps(build_briefing(syncer, limit=args.limit, workspace_root=args.workspace), ensure_ascii=False))
        return 0
    if args.supersede is not None:
        tags_list = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else None
        plat_val = None
        if args.new_content:
            try:
                plat_val = MatrixCoarseMirrorSyncer.validate_platform(args.platform).value
            except ValueError as exc:
                parser.error(str(exc))
        res = syncer.supersede_memory(
            old_record_id=args.supersede,
            new_content=args.new_content,
            topic_group=args.topic if args.new_content else None,
            source_platform=plat_val,
            module_tags=tags_list,
            dedupe_key=args.dedupe_key,
            hard_delete=args.hard_delete,
            allow_canonical=args.allow_canonical,
        )
        sync_receipt = None
        if args.sync:
            active = [r for r in syncer.load_records() if not r.superseded_by]
            _prune_orphan_vectors(active, syncer.hot_dir / "vectors.sqlite")
            _ensure_vectors_cached(active, syncer.hot_dir / "vectors.sqlite")
            sync_receipt = dataclasses.asdict(
                syncer.sync_if_eligible(reason=MirrorSyncReason.MANUAL_FORCE, force=True)
            )
        else:
            syncer.sync_wsl_local_mirror_only()
        print(json.dumps({"result": res, "mirror_sync": sync_receipt}, ensure_ascii=False))
        return 0
    if args.remember is not None:
        try:
            plat_enum = MatrixCoarseMirrorSyncer.validate_platform(args.platform)
        except ValueError as exc:
            parser.error(str(exc))
        tags_list = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else []
        rec, replaced = syncer.add_memory_with_receipt(
            content=args.remember,
            topic_group=args.topic,
            source_platform=plat_enum.value,
            module_tags=tags_list,
            dedupe_key=args.dedupe_key,
            consolidate=not args.no_consolidate,
        )
        active = [r for r in syncer.load_records() if not r.superseded_by]
        _prune_orphan_vectors(active, syncer.hot_dir / "vectors.sqlite")
        _ensure_vectors_cached(active, syncer.hot_dir / "vectors.sqlite")
        sync_receipt = None
        if args.sync:
            sync_receipt = dataclasses.asdict(
                syncer.sync_if_eligible(reason=MirrorSyncReason.MANUAL_FORCE, force=True)
            )
        else:
            syncer.sync_wsl_local_mirror_only()
        print(
            json.dumps(
                {
                    "status": "remembered",
                    "record": dataclasses.asdict(rec),
                    "consolidated_replaced": replaced,
                    "mirror_sync": sync_receipt,
                },
                ensure_ascii=False,
            )
        )
        return 0
    if args.recall is not None:
        hits = [
            dataclasses.asdict(r)
            for r in _search_records(
                syncer.load_records(),
                args.recall,
                limit=max(1, args.limit),
                vector_db_path=syncer.hot_dir / "vectors.sqlite",
            )
        ]
        print(json.dumps({"status": "ok", "query": args.recall, "count": len(hits), "matches": hits}, ensure_ascii=False))
        return 0

    reason_enum = MirrorSyncReason.MANUAL_FORCE if args.force else MirrorSyncReason(args.reason)
    receipt = syncer.sync_if_eligible(reason=reason_enum, force=args.force)
    print(json.dumps(dataclasses.asdict(receipt), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
