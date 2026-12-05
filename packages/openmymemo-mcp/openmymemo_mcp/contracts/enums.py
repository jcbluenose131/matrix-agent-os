from __future__ import annotations

from enum import Enum, IntEnum


class RuntimeMode(str, Enum):
    ONLINE = "online"                 # 雲端主力 + CPU Embed + INT8 CPU Rerank + 正常萃取
    OFFLINE = "offline"               # 本地 Strata 125B Pure + lightweight 重排 + 佇列緩存
    UNCENSORED = "uncensored"         # 本地 Strata 125B Uncensored + lightweight 重排 + 佇列緩存


class RerankMode(str, Enum):
    CROSS_ENCODER = "cross-encoder"
    LIGHTWEIGHT = "lightweight"
    NONE = "none"


class MemorySourcePlatform(str, Enum):
    ANTIGRAVITY = "antigravity"
    OPENCODE = "opencode"
    OPENCLAW = "openclaw"
    OPENMAUSBOT = "openmausbot"
    GROK_BUILD = "grok-build"
    USER_EXPLICIT = "user_explicit"
    SYSTEM_MIGRATION = "system_migration"


class MemoryTrustTier(str, Enum):
    PROVISIONAL_UNVERIFIED = "provisional"   # OpenClaw/OpenCode 剛寫入、尚未經定時去毒巡檢
    CURATED_VERIFIED = "curated"             # 經去毒巡檢或維護者確認之有效記憶
    CANONICAL_CORE = "canonical"             # 核心偏好與重要架構共識
    SUPERSEDED_ARCHIVED = "superseded"       # 已被新決策取代之歷史記憶（不注入 Top-K）
    QUARANTINED_TOXIC = "quarantined"        # 判定為排程廢話、除錯幻覺或損壞之隔離項


class TruthTier(IntEnum):
    TIER1_CODE_AND_MASTER_MAP = 1            # 實體代碼、Matrix_系統總整理.md、1️⃣_模組/*.md
    TIER2_TASK_HANDOFF = 2                   # 00_任務看板.md、handoff_task_<ID>.md、evolution_ledger
    TIER3_SHARED_MEMORY = 3                  # OpenMyMemo 與 memories.lance


class HandoffTrigger(str, Enum):
    CLAIM = "claim"
    CHECKPOINT = "checkpoint"
    PAUSE = "pause"
    BLOCKED = "blocked"
    SUBMIT = "submit"
    CRASH_RECOVERY = "crash_recovery"


class MirrorSyncReason(str, Enum):
    TASK_LIFECYCLE = "task_lifecycle"
    DEBOUNCED_TIMER = "debounced_timer"
    MODE_SWITCH = "mode_switch"
    HYGIENE_SWEEP = "hygiene_sweep"
    MANUAL_FORCE = "manual_force"


class HygieneVerdict(str, Enum):
    KEEP = "keep"
    PROMOTE_CURATED = "promote_curated"
    SUPERSEDE_OLD = "supersede_old"
    PURGE_NOISE = "purge_noise"
    QUARANTINE_TOXIC = "quarantine_toxic"
