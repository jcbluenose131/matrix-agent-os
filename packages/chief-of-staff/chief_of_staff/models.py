#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Chief-of-Staff Orchestrator: 資料模型定義 (Data Models)
"""

from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional, List, Dict, Any


@dataclass
class Loop:
    """未結事項主模型 (待購、差旅子項、雜事、法定期限)"""
    id: Optional[int] = None
    kind: str = "purchase"              # purchase, errand, deadline, compliance
    title: str = ""
    detail: str = ""
    status: str = "open"                # open, in_progress, paused, waiting, done, cancelled
    priority: str = "normal"            # low, normal, high, critical
    parent_trip_id: Optional[int] = None
    est_amount: Optional[float] = None
    currency: str = "TWD"
    due_date: Optional[str] = None      # YYYY-MM-DD
    hard_deadline: Optional[str] = None # YYYY-MM-DD HH:MM
    calendar_event_id: str = ""
    cron_job_id: str = ""
    source_module: str = "manual"       # manual, 17_shopping, 09_health, 21_property, etc.
    source_meta: Dict[str, Any] = field(default_factory=dict)
    last_nudged_at: Optional[str] = None
    nudge_count: int = 0
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    updated_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    closed_at: Optional[str] = None
    close_note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Idea:
    """靈感想法池模型 (隨口記錄、孵化中、升級為正式任務)"""
    id: Optional[int] = None
    title: str = ""
    raw_thought: str = ""
    tags: List[str] = field(default_factory=list)
    status: str = "incubating"          # incubating, promoted, dropped
    promoted_task_id: Optional[int] = None
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    updated_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Trip:
    """行程母卡模型 (聚合機票、住宿、保險、出入境證件)"""
    id: Optional[int] = None
    name: str = ""
    destination: str = ""
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    status: str = "planning"            # planning, confirmed, paused, completed, cancelled
    metadata: Dict[str, Any] = field(default_factory=dict)  # 結構化元數據 (PNR, 航班號, 航廈, 飯店, 備註)
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    updated_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    def days_until_start(self, today: Optional[datetime] = None) -> Optional[int]:
        """計算距離行程開始日的天數 (ΔD = target_date - today)"""
        if not self.start_date:
            return None
        try:
            target = datetime.strptime(self.start_date[:10], "%Y-%m-%d").date()
            ref = (today or datetime.now()).date()
            return (target - ref).days
        except Exception:
            return None

    def lifecycle_stage(self, today: Optional[datetime] = None) -> str:
        """
        時間軸錨定生命週期階段判定 (Timeline-Anchored Lifecycle State Machine)
        徹底擺脫硬編碼過期機制：
        - status 為 completed, cancelled, paused -> 直接遵循人工明確標記
        - 依據目標開始日 ΔD 自動推算：
            ΔD > 90 天: 'dormant' (休眠靜默期，永不過期，0打擾)
            30 < ΔD <= 90 天: 'planning' (規劃窗口期)
            7 < ΔD <= 30 天: 'active' (活躍推進期)
            0 <= ΔD <= 7 天: 'imminent' (臨行衝刺期)
            ΔD < 0 天:
                若 end_date 存在且今天 <= end_date -> 'imminent' (旅程進行中)
                否則 -> 'completed' (已自然圓滿落幕)
        """
        if self.status in ("completed", "cancelled", "paused"):
            return self.status

        delta = self.days_until_start(today=today)
        if delta is None:
            return "planning"

        if delta > 90:
            return "dormant"
        elif 30 < delta <= 90:
            return "planning"
        elif 7 < delta <= 30:
            return "active"
        elif 0 <= delta <= 7:
            return "imminent"
        else:
            if self.end_date:
                try:
                    end_target = datetime.strptime(self.end_date[:10], "%Y-%m-%d").date()
                    ref_d = (today or datetime.now()).date()
                    if ref_d <= end_target:
                        return "imminent"
                except Exception:
                    pass
            return "completed"

    def stage_badge(self, today: Optional[datetime] = None) -> str:
        """階段狀態標籤 (純商務文字)"""
        stage = self.lifecycle_stage(today=today)
        delta = self.days_until_start(today=today)
        d_str = f" (D{'+' if delta is not None and delta > 0 else ''}{delta}天)" if delta is not None else ""
        status_prefix = "已定案・" if self.status == "confirmed" else "待定規劃・"

        badges = {
            "dormant": f"[{status_prefix}遠期觀望{d_str}]",
            "planning": f"[{status_prefix}規劃窗口{d_str}]",
            "active": f"[{status_prefix}活躍推進{d_str}]",
            "imminent": f"[{status_prefix}臨行準備{d_str}]",
            "completed": "[已歸檔]",
            "cancelled": "[已取消]",
            "paused": "[已暫停]"
        }
        return badges.get(stage, f"[{stage}]")

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["lifecycle_stage"] = self.lifecycle_stage()
        d["days_until_start"] = self.days_until_start()
        d["stage_badge"] = self.stage_badge()
        return d


@dataclass
class LoopEvent:
    """稽核與撤回日誌模型 (Undo 支援)"""
    id: Optional[int] = None
    loop_id: int = 0
    event_type: str = "created"         # created, status_change, auto_booked, undone
    old_state: Optional[str] = None     # JSON string
    new_state: Optional[str] = None     # JSON string
    actor: str = "ceo"                  # ceo, antigravity, opencode
    note: str = ""
    timestamp: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Project:
    """重大里程碑專案模型 (DV綠卡、房產翻修、公司設立、跨國稅務)"""
    id: Optional[int] = None
    key: str = ""                       # e.g. "dv-2027"
    title: str = ""
    category: str = "immigration"       # immigration, property, legal, finance
    current_stage: int = 0
    status: str = "active"              # active, pending, paused, completed
    stages: List[Dict[str, Any]] = field(default_factory=list)
    local_assets: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    updated_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def active_stage_info(self) -> Optional[Dict[str, Any]]:
        if 0 <= self.current_stage < len(self.stages):
            return self.stages[self.current_stage]
        return None

    def stage_badge(self) -> str:
        stage = self.active_stage_info()
        if not stage:
            return "[已完結]"
        return f"[Stage {self.current_stage}: {stage.get('name', '進行中')}]"


@dataclass
class Proposal:
    """背景未竟圈預研提案與四道把關分流模型 (Background Scout & Gatekeeper Proposal)"""
    id: Optional[int] = None
    fingerprint: str = ""
    dossier_key: str = ""
    circle_type: str = "HALF_CLOSED_PAID"     # HALF_CLOSED_PAID, ASYMMETRIC_RISK, AXIOM_DRIFT
    slot_key: str = ""
    title: str = ""
    trigger_evidence: str = ""
    homework_summary: str = ""
    homework_detail: str = ""
    requires_user_reply: bool = False
    interruption_score: float = 0.0
    gate_verdict: str = "SILENT_PREWORK"      # PROACTIVE_SHIELD, SILENT_PREWORK, BLOCKED_STALE, BLOCKED_DEDUP, BLOCKED_TABOO
    gate_reason: str = ""
    delivery_status: str = "pending"          # pending, delivered, cached_silent, dismissed
    delivered_via: str = ""
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    updated_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    delivered_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

