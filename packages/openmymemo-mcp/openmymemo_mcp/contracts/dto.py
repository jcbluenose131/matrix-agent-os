from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
from .enums import (
    HygieneVerdict,
    MemorySourcePlatform,
    MemoryTrustTier,
    MirrorSyncReason,
    RerankMode,
    RuntimeMode,
)


# ── 1. 0-VRAM CPU Reranker & 離網佇列 DTO ──
@dataclass(frozen=True, slots=True)
class TeiRerankRequest:
    query: str
    texts: tuple[str, ...]
    truncate: bool = True
    raw_scores: bool = False


@dataclass(frozen=True, slots=True)
class TeiRerankScoreItem:
    index: int
    score: float


@dataclass(frozen=True, slots=True)
class CpuRerankerHealth:
    status: str                              # "ok" | "degraded"
    model_id: str                            # "BAAI/bge-reranker-base"
    quantization: str                        # "dynamic_int8"
    vram_used_mib: int                       # 剛性不變量：必須恆為 0
    ram_rss_mib: float
    threads: int
    uptime_sec: float

    def __post_init__(self) -> None:
        if self.vram_used_mib != 0:
            try:
                from .errors import VramViolationError
                raise VramViolationError(
                    f"0-VRAM invariant violated: vram_used_mib={self.vram_used_mib} (expected 0)"
                )
            except ImportError:
                raise ValueError(
                    f"0-VRAM invariant violated: vram_used_mib={self.vram_used_mib} (expected 0)"
                )


@dataclass(frozen=True, slots=True)
class OfflineMemoryQueueItem:
    queue_id: str
    session_id: str
    agent_id: str
    user_text: str
    assistant_summary: str
    captured_at_iso: str
    runtime_mode: RuntimeMode


@dataclass(frozen=True, slots=True)
class OfflineHydrationReceipt:
    processed_count: int
    stored_count: int
    skipped_noise_count: int
    remaining_in_queue: int
    elapsed_ms: float


# ── 2. 檔案指紋、閃退麵包屑、逐任務交接卡與版本帳本 DTO ──
@dataclass(frozen=True, slots=True)
class FileFingerprint:
    rel_path: str
    sha256: str
    mtime_epoch: float
    size_bytes: int


@dataclass(frozen=True, slots=True)
class CrashBreadcrumbSnapshot:
    task_id: int
    host_tag: str                            # "LOCAL-HOST" | "LAPTOP-4060"
    target_modules: tuple[str, ...]
    touched_files: tuple[FileFingerprint, ...]
    last_test_cmd: str | None
    last_test_exit_code: int | None
    last_note: str
    captured_at_iso: str


@dataclass(frozen=True, slots=True)
class TaskHandoffPacket:
    task_id: int
    title: str
    status: str                              # "in_progress" | "paused" | "blocked" | "todo"
    owner_actor: str                         # "antigravity" | "opencode" | "main"
    host_tag: str
    dod_summary: str                         # 1. 任務目標與驗收定義
    completed_artifacts: tuple[str, ...]     # 2. 已完成並驗證之產物與路徑
    exact_blocker: str                       # 3. 當前精確斷點/阻塞點
    next_atomic_actions: tuple[str, ...]     # 4. 下一步 1~3 個原子動作
    guardrails: tuple[str, ...]              # 5. 本任務專屬禁區
    breadcrumbs: CrashBreadcrumbSnapshot | None
    markdown_path: str                       # "./handoffs/handoff_task_<ID>.md"
    updated_at_iso: str


@dataclass(frozen=True, slots=True)
class EvolutionLedgerEntry:
    ledger_id: int
    task_id: int | None
    milestone_code: str                      # 例："BT-106" 或 "TASK-171"
    module_ids: tuple[str, ...]              # 例：("08_finance", "19_finance-dashboard")
    quarter_tag: str                         # 例："2026-Q4"
    completed_at_iso: str
    actor: str
    title: str
    root_cause: str
    solution_summary: str
    verification_metrics: str
    file_fingerprints: tuple[FileFingerprint, ...]
    backup_zone_ref: str | None              # 對齊 16_backup Z0..Z9


# ── 3. 總圖錨點編譯與跨模組相依審計 DTO ──
@dataclass(frozen=True, slots=True)
class ModuleSpecCard:
    module_id: str                           # "01" .. "27"
    slug: str                                # "01_morning-intel" .. "27_vision"
    display_name: str
    entry_cli: str
    skill_name: str
    obsidian_spec_path: str
    overview_row_md: str                     # 總圖頂部速查表單行 Markdown
    section3_detail_md: str                  # 總圖第 3 章 <!-- MODULE:XX:START/END --> 區塊完整 Markdown
    upstream_modules: tuple[str, ...]
    downstream_modules: tuple[str, ...]
    spec_sha256: str
    last_modified_iso: str


@dataclass(frozen=True, slots=True)
class MasterMapCompileReceipt:
    master_map_path: str
    knowledge_index_path: str
    modules_compiled: int                    # 必為 27
    anchors_verified: int                    # 必為 27
    duplicate_headings_found: int            # 必為 0
    bytes_written: int
    changed: bool


@dataclass(frozen=True, slots=True)
class ImpactAuditReport:
    changed_modules: tuple[str, ...]
    downstream_blast_radius: tuple[str, ...]
    stale_downstream_specs: tuple[str, ...]
    orphan_dirs_found: tuple[str, ...]
    stale_memory_ids_flagged: tuple[str, ...]
    contracts_passed: bool
    master_map_synced: bool


# ── 4. OpenMyMemo 防磨損聚合鏡像與定時去毒 DTO ──
@dataclass(frozen=True, slots=True)
class SharedMemoryRecord:
    record_id: str
    topic_group: str                         # 聚合主題：profile | architecture | lessons | workflows | decisions | handoff
    source_platform: MemorySourcePlatform
    trust_tier: MemoryTrustTier
    module_tags: tuple[str, ...]
    content: str
    content_sha256: str
    created_at_iso: str
    updated_at_iso: str
    superseded_by: str | None = None
    dedupe_key: str | None = None


@dataclass(frozen=True, slots=True)
class CoarseMirrorReceipt:
    reason: MirrorSyncReason
    hot_source_dir: str
    synology_mirror_dir: str
    wsl_ext4_corpus_dir: str
    topic_files_written: int                 # 硬上限 <= 6
    skipped_unchanged: int
    debounce_blocked: bool

    def __post_init__(self) -> None:
        if self.topic_files_written > 6 or self.topic_files_written < 0:
            try:
                from .errors import NasSyncStormGuardError
                raise NasSyncStormGuardError(
                    f"NAS sync storm guard violated: topic_files_written={self.topic_files_written} (max 6)"
                )
            except ImportError:
                raise ValueError(
                    f"NAS sync storm guard violated: topic_files_written={self.topic_files_written} (max 6)"
                )


@dataclass(frozen=True, slots=True)
class HygieneSweepReport:
    scanned_lancedb_rows: int
    scanned_openmymemo_items: int
    purged_cron_noise_count: int
    quarantined_toxic_count: int
    superseded_conflict_count: int
    promoted_curated_count: int
    reclaimed_disk_mb: float
    sweep_at_iso: str
