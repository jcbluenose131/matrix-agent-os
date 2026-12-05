from __future__ import annotations

from pathlib import Path
from typing import Protocol, Sequence, runtime_checkable
from .dto import (
    CoarseMirrorReceipt,
    CpuRerankerHealth,
    CrashBreadcrumbSnapshot,
    EvolutionLedgerEntry,
    HygieneSweepReport,
    ImpactAuditReport,
    MasterMapCompileReceipt,
    ModuleSpecCard,
    OfflineHydrationReceipt,
    OfflineMemoryQueueItem,
    TaskHandoffPacket,
    TeiRerankRequest,
    TeiRerankScoreItem,
)
from .enums import HandoffTrigger, MirrorSyncReason, RuntimeMode


@runtime_checkable
class CpuRerankerService(Protocol):
    def rerank(self, req: TeiRerankRequest) -> tuple[TeiRerankScoreItem, ...]: ...
    def health(self) -> CpuRerankerHealth: ...


@runtime_checkable
class OfflineQueueHydrator(Protocol):
    def enqueue_turn(self, item: OfflineMemoryQueueItem) -> int: ...
    def drain_to_lancedb(self, batch_limit: int = 50) -> OfflineHydrationReceipt: ...


@runtime_checkable
class EvolutionLedgerStore(Protocol):
    def record_milestone(self, entry: EvolutionLedgerEntry) -> int: ...
    def query_by_module(self, module_slug: str, limit: int = 5) -> tuple[EvolutionLedgerEntry, ...]: ...
    def render_rolling_master_record(self, recent_limit: int = 15) -> Path: ...
    def render_quarterly_shards(self) -> tuple[Path, ...]: ...


@runtime_checkable
class HandoffPacketManager(Protocol):
    def capture_breadcrumbs(self, task_id: int, target_modules: Sequence[str]) -> CrashBreadcrumbSnapshot: ...
    def write_handoff_packet(self, packet: TaskHandoffPacket, trigger: HandoffTrigger) -> Path: ...
    def archive_completed_handoff(self, task_id: int, quarter_tag: str) -> None: ...


@runtime_checkable
class MasterMapCompiler(Protocol):
    def run_initial_union_alignment(self, dry_run: bool = False) -> MasterMapCompileReceipt: ...
    def compile_modules(self, changed_module_ids: Sequence[str] | None = None) -> MasterMapCompileReceipt: ...
    def validate_integrity(self) -> MasterMapCompileReceipt: ...


@runtime_checkable
class DependencyImpactAuditor(Protocol):
    def compute_blast_radius(self, changed_modules: Sequence[str]) -> ImpactAuditReport: ...
    def detect_orphan_directories(self) -> tuple[str, ...]: ...


@runtime_checkable
class CoarseMirrorSyncer(Protocol):
    def sync_if_eligible(self, reason: MirrorSyncReason, force: bool = False) -> CoarseMirrorReceipt: ...


@runtime_checkable
class MemoryHygieneCurator(Protocol):
    def run_sweep(self, dry_run: bool = False, compact_lancedb: bool = True) -> HygieneSweepReport: ...
