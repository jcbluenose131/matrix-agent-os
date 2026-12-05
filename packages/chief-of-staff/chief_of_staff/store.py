#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Chief-of-Staff Orchestrator: SQLite 儲存與狀態機 (Store & State Machine)
實體位置: ./data/secretary.db (./data/secretary.db)
特點:
1. WAL 模式防鎖定
2. 完整稽核日誌與 Undo 撤回支援
3. 與模組檔案、專案卷宗統一存放於 D 槽模組目錄 data/ 下，保持 100% 可攜性
"""

import os
import json
import sqlite3
import logging
from datetime import datetime
from typing import Optional, List, Dict, Any, Tuple
from chief_of_staff.models import Loop, Idea, Trip, LoopEvent, Project, Proposal

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("secretary.store")

MODULE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB_PATH = os.path.join(MODULE_DIR, "data", "secretary.db")


class SecretaryStore:
    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA busy_timeout = 30000;")
        return conn

    def _init_db(self):
        """初始化資料庫表結構"""
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS loops (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                kind            TEXT NOT NULL,
                title           TEXT NOT NULL,
                detail          TEXT DEFAULT '',
                status          TEXT NOT NULL DEFAULT 'open',
                priority        TEXT DEFAULT 'normal',
                parent_trip_id  INTEGER,
                est_amount      REAL,
                currency        TEXT DEFAULT 'TWD',
                due_date        TEXT,
                hard_deadline   TEXT,
                calendar_event_id TEXT DEFAULT '',
                cron_job_id     TEXT DEFAULT '',
                source_module   TEXT DEFAULT 'manual',
                source_meta     TEXT DEFAULT '{}',
                last_nudged_at  TEXT,
                nudge_count     INTEGER DEFAULT 0,
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL,
                closed_at       TEXT,
                close_note      TEXT
            );
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS ideas (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                title           TEXT NOT NULL,
                raw_thought     TEXT NOT NULL,
                tags            TEXT DEFAULT '[]',
                status          TEXT DEFAULT 'incubating',
                promoted_task_id INTEGER,
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL
            );
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS trips (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                name            TEXT NOT NULL,
                destination     TEXT NOT NULL,
                start_date      TEXT,
                end_date        TEXT,
                status          TEXT DEFAULT 'planning',
                metadata        TEXT DEFAULT '{}',
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL
            );
            """)

            # 遷移檢查: 若既有表無 metadata 欄位則動態擴充
            cursor.execute("PRAGMA table_info(trips)")
            trip_cols = [r[1] for r in cursor.fetchall()]
            if "metadata" not in trip_cols:
                cursor.execute("ALTER TABLE trips ADD COLUMN metadata TEXT DEFAULT '{}'")

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS projects (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                key             TEXT UNIQUE NOT NULL,
                title           TEXT NOT NULL,
                category        TEXT NOT NULL,
                current_stage   INTEGER DEFAULT 0,
                status          TEXT DEFAULT 'active',
                stages_json     TEXT NOT NULL,
                local_assets_json TEXT NOT NULL,
                metadata_json   TEXT DEFAULT '{}',
                created_at      TEXT NOT NULL,
                updated_at      TEXT NOT NULL
            );
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS loop_events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                loop_id         INTEGER NOT NULL,
                event_type      TEXT NOT NULL,
                old_state       TEXT,
                new_state       TEXT,
                actor           TEXT DEFAULT 'ceo',
                note            TEXT,
                timestamp       TEXT NOT NULL
            );
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS proposals (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint          TEXT UNIQUE NOT NULL,
                dossier_key          TEXT NOT NULL,
                circle_type          TEXT NOT NULL,
                slot_key             TEXT NOT NULL,
                title                TEXT NOT NULL,
                trigger_evidence     TEXT DEFAULT '',
                homework_summary     TEXT NOT NULL,
                homework_detail      TEXT DEFAULT '',
                requires_user_reply  INTEGER DEFAULT 0,
                interruption_score   REAL DEFAULT 0.0,
                gate_verdict         TEXT NOT NULL,
                gate_reason          TEXT DEFAULT '',
                delivery_status      TEXT DEFAULT 'pending',
                delivered_via        TEXT DEFAULT '',
                created_at           TEXT NOT NULL,
                updated_at           TEXT NOT NULL,
                delivered_at         TEXT
            );
            """)
            conn.commit()

    # =========================================================================
    # Loops (未結事項) CRUD
    # =========================================================================

    def create_loop(self, loop: Loop, actor: str = "ceo", note: str = "建立事項") -> Loop:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        loop.created_at = now
        loop.updated_at = now

        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO loops (
                    kind, title, detail, status, priority, parent_trip_id,
                    est_amount, currency, due_date, hard_deadline,
                    calendar_event_id, cron_job_id, source_module, source_meta,
                    last_nudged_at, nudge_count, created_at, updated_at,
                    closed_at, close_note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                loop.kind, loop.title, loop.detail, loop.status, loop.priority, loop.parent_trip_id,
                loop.est_amount, loop.currency, loop.due_date, loop.hard_deadline,
                loop.calendar_event_id, loop.cron_job_id, loop.source_module, json.dumps(loop.source_meta, ensure_ascii=False),
                loop.last_nudged_at, loop.nudge_count, loop.created_at, loop.updated_at,
                loop.closed_at, loop.close_note
            ))
            loop.id = cursor.lastrowid

            # 記錄事件
            cursor.execute("""
                INSERT INTO loop_events (loop_id, event_type, old_state, new_state, actor, note, timestamp)
                VALUES (?, 'created', NULL, ?, ?, ?, ?)
            """, (loop.id, json.dumps(loop.to_dict(), ensure_ascii=False), actor, note, now))
            conn.commit()

        return loop

    def get_loop(self, loop_id: int) -> Optional[Loop]:
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM loops WHERE id = ?", (loop_id,))
            row = cursor.fetchone()
            if not row:
                return None
            return self._row_to_loop(row)

    def list_loops(self, status: Optional[str] = "open", kind: Optional[str] = None, parent_trip_id: Optional[int] = None) -> List[Loop]:
        query = "SELECT * FROM loops WHERE 1=1"
        params: List[Any] = []

        if status == "active":
            query += " AND status IN ('open', 'in_progress', 'waiting')"
        elif status == "all":
            pass
        elif status:
            query += " AND status = ?"
            params.append(status)

        if kind:
            query += " AND kind = ?"
            params.append(kind)

        if parent_trip_id is not None:
            query += " AND parent_trip_id = ?"
            params.append(parent_trip_id)

        query += " ORDER BY id DESC"

        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return [self._row_to_loop(row) for row in cursor.fetchall()]

    def update_loop(self, loop: Loop, actor: str = "ceo", note: str = "更新事項") -> Loop:
        old_loop = self.get_loop(loop.id)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        loop.updated_at = now

        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE loops SET
                    kind = ?, title = ?, detail = ?, status = ?, priority = ?,
                    parent_trip_id = ?, est_amount = ?, currency = ?, due_date = ?,
                    hard_deadline = ?, calendar_event_id = ?, cron_job_id = ?,
                    source_module = ?, source_meta = ?, last_nudged_at = ?,
                    nudge_count = ?, updated_at = ?, closed_at = ?, close_note = ?
                WHERE id = ?
            """, (
                loop.kind, loop.title, loop.detail, loop.status, loop.priority,
                loop.parent_trip_id, loop.est_amount, loop.currency, loop.due_date,
                loop.hard_deadline, loop.calendar_event_id, loop.cron_job_id,
                loop.source_module, json.dumps(loop.source_meta, ensure_ascii=False),
                loop.last_nudged_at, loop.nudge_count, loop.updated_at,
                loop.closed_at, loop.close_note, loop.id
            ))

            cursor.execute("""
                INSERT INTO loop_events (loop_id, event_type, old_state, new_state, actor, note, timestamp)
                VALUES (?, 'status_change', ?, ?, ?, ?, ?)
            """, (
                loop.id,
                json.dumps(old_loop.to_dict() if old_loop else {}, ensure_ascii=False),
                json.dumps(loop.to_dict(), ensure_ascii=False),
                actor, note, now
            ))
            conn.commit()

        return loop

    def close_loop(self, loop_id: int, note: str = "已購買/完成", actor: str = "ceo") -> Optional[Loop]:
        loop = self.get_loop(loop_id)
        if not loop:
            return None
        loop.status = "done"
        loop.closed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        loop.close_note = note
        return self.update_loop(loop, actor=actor, note=f"結案: {note}")

    def cancel_loop(self, loop_id: int, note: str = "取消", actor: str = "ceo") -> Optional[Loop]:
        loop = self.get_loop(loop_id)
        if not loop:
            return None
        loop.status = "cancelled"
        loop.closed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        loop.close_note = note
        return self.update_loop(loop, actor=actor, note=f"取消事項: {note}")

    def undo_last_event(self, loop_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """撤回最近一次事件 (支援結案撤回還原)"""
        with self._get_conn() as conn:
            cursor = conn.cursor()
            if loop_id is not None:
                cursor.execute("""
                    SELECT * FROM loop_events
                    WHERE loop_id = ? AND event_type IN ('status_change', 'auto_booked')
                    ORDER BY id DESC LIMIT 1
                """, (loop_id,))
            else:
                cursor.execute("""
                    SELECT * FROM loop_events
                    WHERE event_type IN ('status_change', 'auto_booked')
                    ORDER BY id DESC LIMIT 1
                """)
            event = cursor.fetchone()
            if not event or not event["old_state"]:
                return None

            old_state_dict = json.loads(event["old_state"])
            restored_loop = Loop(**old_state_dict)
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            restored_loop.updated_at = now

            cursor.execute("""
                UPDATE loops SET
                    kind = ?, title = ?, detail = ?, status = ?, priority = ?,
                    parent_trip_id = ?, est_amount = ?, currency = ?, due_date = ?,
                    hard_deadline = ?, calendar_event_id = ?, cron_job_id = ?,
                    source_module = ?, source_meta = ?, last_nudged_at = ?,
                    nudge_count = ?, updated_at = ?, closed_at = ?, close_note = ?
                WHERE id = ?
            """, (
                restored_loop.kind, restored_loop.title, restored_loop.detail, restored_loop.status,
                restored_loop.priority, restored_loop.parent_trip_id, restored_loop.est_amount,
                restored_loop.currency, restored_loop.due_date, restored_loop.hard_deadline,
                restored_loop.calendar_event_id, restored_loop.cron_job_id, restored_loop.source_module,
                json.dumps(restored_loop.source_meta, ensure_ascii=False), restored_loop.last_nudged_at,
                restored_loop.nudge_count, restored_loop.updated_at, restored_loop.closed_at,
                restored_loop.close_note, restored_loop.id
            ))

            cursor.execute("""
                INSERT INTO loop_events (loop_id, event_type, old_state, new_state, actor, note, timestamp)
                VALUES (?, 'undone', ?, ?, 'ceo', '使用者指令撤回上一步操作', ?)
            """, (restored_loop.id, event["new_state"], json.dumps(restored_loop.to_dict(), ensure_ascii=False), now))

            conn.commit()
            return {"restored_loop": restored_loop, "event_id": event["id"]}

    # =========================================================================
    # Ideas (靈感池) CRUD
    # =========================================================================

    def create_idea(self, title: str, raw_thought: str, tags: Optional[List[str]] = None) -> Idea:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tags_json = json.dumps(tags or [], ensure_ascii=False)
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO ideas (title, raw_thought, tags, status, promoted_task_id, created_at, updated_at)
                VALUES (?, ?, ?, 'incubating', NULL, ?, ?)
            """, (title, raw_thought, tags_json, now, now))
            idea_id = cursor.lastrowid
            conn.commit()

        return Idea(id=idea_id, title=title, raw_thought=raw_thought, tags=tags or [], status="incubating", created_at=now, updated_at=now)

    def list_ideas(self, status: str = "incubating") -> List[Idea]:
        with self._get_conn() as conn:
            cursor = conn.cursor()
            if status == "all":
                cursor.execute("SELECT * FROM ideas ORDER BY id DESC")
            else:
                cursor.execute("SELECT * FROM ideas WHERE status = ? ORDER BY id DESC", (status,))
            rows = cursor.fetchall()
            return [
                Idea(
                    id=r["id"], title=r["title"], raw_thought=r["raw_thought"],
                    tags=json.loads(r["tags"] or "[]"), status=r["status"],
                    promoted_task_id=r["promoted_task_id"], created_at=r["created_at"],
                    updated_at=r["updated_at"]
                ) for r in rows
            ]

    def get_idea(self, idea_id: int) -> Optional[Idea]:
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM ideas WHERE id = ?", (idea_id,))
            r = cursor.fetchone()
            if not r:
                return None
            return Idea(
                id=r["id"], title=r["title"], raw_thought=r["raw_thought"],
                tags=json.loads(r["tags"] or "[]"), status=r["status"],
                promoted_task_id=r["promoted_task_id"], created_at=r["created_at"],
                updated_at=r["updated_at"]
            )

    def mark_idea_promoted(self, idea_id: int, task_id: int):
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE ideas SET status = 'promoted', promoted_task_id = ?, updated_at = ?
                WHERE id = ?
            """, (task_id, now, idea_id))
            conn.commit()

    # =========================================================================
    # Trips (行程母卡) CRUD
    # =========================================================================

    def create_trip(
        self,
        name: str,
        destination: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        status: str = "planning",
        metadata: Optional[Dict[str, Any]] = None
    ) -> Trip:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        meta_str = json.dumps(metadata or {}, ensure_ascii=False)
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO trips (name, destination, start_date, end_date, status, metadata, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (name, destination, start_date, end_date, status, meta_str, now, now))
            trip_id = cursor.lastrowid
            conn.commit()

        return Trip(
            id=trip_id, name=name, destination=destination,
            start_date=start_date, end_date=end_date, status=status,
            metadata=metadata or {}, created_at=now, updated_at=now
        )

    def list_trips(self, status: Optional[str] = None) -> List[Trip]:
        query = "SELECT * FROM trips WHERE 1=1"
        params = []
        if status:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY id DESC"

        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return [self._row_to_trip(r) for r in cursor.fetchall()]

    def get_trip(self, trip_id: int) -> Optional[Trip]:
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM trips WHERE id = ?", (trip_id,))
            r = cursor.fetchone()
            if not r:
                return None
            return self._row_to_trip(r)

    def update_trip_status(self, trip_id: int, status: str) -> bool:
        return bool(self.update_trip(trip_id=trip_id, status=status))

    def update_trip(
        self,
        trip_id: int,
        name: Optional[str] = None,
        destination: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        status: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        merge_metadata: bool = True
    ) -> Optional[Trip]:
        """全欄位動態更新行程母卡，支援 metadata JSON 字典合併"""
        existing = self.get_trip(trip_id)
        if not existing:
            return None

        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        updates = ["updated_at = ?"]
        params = [now]

        if name is not None:
            updates.append("name = ?")
            params.append(name)
        if destination is not None:
            updates.append("destination = ?")
            params.append(destination)
        if start_date is not None:
            updates.append("start_date = ?")
            params.append(start_date)
        if end_date is not None:
            updates.append("end_date = ?")
            params.append(end_date)
        if status is not None:
            updates.append("status = ?")
            params.append(status)
        if metadata is not None:
            if merge_metadata:
                final_meta = dict(existing.metadata)
                final_meta.update(metadata)
            else:
                final_meta = metadata
            updates.append("metadata = ?")
            params.append(json.dumps(final_meta, ensure_ascii=False))

        params.append(trip_id)
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(f"UPDATE trips SET {', '.join(updates)} WHERE id = ?", params)
            conn.commit()
            if cursor.rowcount > 0:
                return self.get_trip(trip_id)
        return None

    def find_trip(self, keyword: str, status: Optional[str] = None) -> Optional[Trip]:
        """依關鍵字與同義詞語義智能匹配行程母卡"""
        trips = self.list_trips(status=status)
        kw = keyword.strip().lower()
        if not kw:
            return None

        # 1. 優先精準包含
        for t in trips:
            if kw in t.name.lower() or (t.destination and kw in t.destination.lower()):
                return t

        # 2. 概念同義詞族系匹配 (例如: 過年 <=> 春節 <=> 返台 <=> 台灣 <=> TPE)
        synonym_clusters = [
            {"春節", "過年", "返台", "回台", "台灣", "tpe"},
            {"澳洲", "雪梨", "墨爾本", "syd", "mel"},
            {"胡志明", "越南", "sgn"},
            {"日本", "東京", "大阪", "nrt", "hnd", "kix"}
        ]
        for cluster in synonym_clusters:
            if any(term in kw for term in cluster):
                for t in trips:
                    t_text = (t.name + " " + (t.destination or "")).lower()
                    if any(term in t_text for term in cluster):
                        return t

        return None

    def _row_to_trip(self, row: sqlite3.Row) -> Trip:
        keys = row.keys()
        meta = {}
        if "metadata" in keys and row["metadata"]:
            try:
                meta = json.loads(row["metadata"])
            except Exception:
                meta = {}
        return Trip(
            id=row["id"],
            name=row["name"],
            destination=row["destination"],
            start_date=row["start_date"],
            end_date=row["end_date"],
            status=row["status"],
            metadata=meta,
            created_at=row["created_at"],
            updated_at=row["updated_at"]
        )

    # =========================================================================
    # Projects (重大里程碑專案) CRUD
    # =========================================================================

    def save_project(self, project: Project) -> Project:
        """建立或更新重大里程碑專案 (支援 key 唯一衝突覆寫)"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        project.updated_at = now
        if not project.created_at:
            project.created_at = now

        stages_str = json.dumps(project.stages, ensure_ascii=False)
        assets_str = json.dumps(project.local_assets, ensure_ascii=False)
        meta_str = json.dumps(project.metadata, ensure_ascii=False)

        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM projects WHERE key = ?", (project.key,))
            existing = cursor.fetchone()

            if existing:
                project.id = existing["id"]
                cursor.execute("""
                    UPDATE projects SET
                        title = ?,
                        category = ?,
                        current_stage = ?,
                        status = ?,
                        stages_json = ?,
                        local_assets_json = ?,
                        metadata_json = ?,
                        updated_at = ?
                    WHERE id = ?
                """, (
                    project.title,
                    project.category,
                    project.current_stage,
                    project.status,
                    stages_str,
                    assets_str,
                    meta_str,
                    now,
                    project.id
                ))
            else:
                cursor.execute("""
                    INSERT INTO projects (
                        key, title, category, current_stage, status,
                        stages_json, local_assets_json, metadata_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    project.key,
                    project.title,
                    project.category,
                    project.current_stage,
                    project.status,
                    stages_str,
                    assets_str,
                    meta_str,
                    project.created_at,
                    now
                ))
                project.id = cursor.lastrowid
            conn.commit()

        return project

    def get_project(self, key_or_id: Any) -> Optional[Project]:
        """依 key 或 id 取得專案"""
        with self._get_conn() as conn:
            cursor = conn.cursor()
            if isinstance(key_or_id, int) or (isinstance(key_or_id, str) and key_or_id.isdigit()):
                cursor.execute("SELECT * FROM projects WHERE id = ? OR key = ?", (int(key_or_id), str(key_or_id)))
            else:
                cursor.execute("SELECT * FROM projects WHERE key = ?", (str(key_or_id),))
            row = cursor.fetchone()
            if not row:
                return None
            return self._row_to_project(row)

    def list_projects(self, status: Optional[str] = None) -> List[Project]:
        """列出專案清單"""
        query = "SELECT * FROM projects WHERE 1=1"
        params = []
        if status:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY id ASC"

        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return [self._row_to_project(r) for r in cursor.fetchall()]

    def advance_project_stage(self, key: str, next_stage: Optional[int] = None, note: str = "") -> Optional[Project]:
        """推進專案至下一階段"""
        project = self.get_project(key)
        if not project:
            return None

        if next_stage is not None:
            project.current_stage = next_stage
        else:
            project.current_stage += 1

        if note:
            project.metadata.setdefault("stage_notes", {})[str(project.current_stage)] = {
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "note": note
            }

        return self.save_project(project)

    def _row_to_project(self, row: sqlite3.Row) -> Project:
        try:
            stages = json.loads(row["stages_json"]) if row["stages_json"] else []
        except Exception:
            stages = []
        try:
            assets = json.loads(row["local_assets_json"]) if row["local_assets_json"] else []
        except Exception:
            assets = []
        try:
            meta = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
        except Exception:
            meta = {}

        return Project(
            id=row["id"],
            key=row["key"],
            title=row["title"],
            category=row["category"],
            current_stage=row["current_stage"],
            status=row["status"],
            stages=stages,
            local_assets=assets,
            metadata=meta,
            created_at=row["created_at"],
            updated_at=row["updated_at"]
        )

    # =========================================================================
    # Helper
    # =========================================================================

    def _row_to_loop(self, row: sqlite3.Row) -> Loop:
        meta = json.loads(row["source_meta"]) if row["source_meta"] else {}
        return Loop(
            id=row["id"], kind=row["kind"], title=row["title"], detail=row["detail"],
            status=row["status"], priority=row["priority"], parent_trip_id=row["parent_trip_id"],
            est_amount=row["est_amount"], currency=row["currency"], due_date=row["due_date"],
            hard_deadline=row["hard_deadline"], calendar_event_id=row["calendar_event_id"],
            cron_job_id=row["cron_job_id"], source_module=row["source_module"], source_meta=meta,
            last_nudged_at=row["last_nudged_at"], nudge_count=row["nudge_count"],
            created_at=row["created_at"], updated_at=row["updated_at"],
            closed_at=row["closed_at"], close_note=row["close_note"]
        )

    # =========================================================================
    # Proposals (背景預研提案與四關把關佇列) CRUD
    # =========================================================================

    def save_proposal(self, proposal: Proposal, preserve_delivered: bool = True) -> Proposal:
        """新增或更新背景預研提案（依 fingerprint 唯一鍵防重；已送達或已忽略之提案預設維持原狀態不重複打擾）"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        proposal.updated_at = now
        if not proposal.created_at:
            proposal.created_at = now

        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM proposals WHERE fingerprint = ?", (proposal.fingerprint,))
            existing = cursor.fetchone()

            if existing:
                proposal.id = existing["id"]
                proposal.created_at = existing["created_at"]
                if preserve_delivered and existing["delivery_status"] in ("delivered", "dismissed"):
                    proposal.delivery_status = existing["delivery_status"]
                    proposal.delivered_via = existing["delivered_via"] or proposal.delivered_via
                    proposal.delivered_at = existing["delivered_at"] or proposal.delivered_at

                cursor.execute("""
                    UPDATE proposals SET
                        dossier_key = ?,
                        circle_type = ?,
                        slot_key = ?,
                        title = ?,
                        trigger_evidence = ?,
                        homework_summary = ?,
                        homework_detail = ?,
                        requires_user_reply = ?,
                        interruption_score = ?,
                        gate_verdict = ?,
                        gate_reason = ?,
                        delivery_status = ?,
                        delivered_via = ?,
                        updated_at = ?,
                        delivered_at = ?
                    WHERE id = ?
                """, (
                    proposal.dossier_key,
                    proposal.circle_type,
                    proposal.slot_key,
                    proposal.title,
                    proposal.trigger_evidence,
                    proposal.homework_summary,
                    proposal.homework_detail,
                    1 if proposal.requires_user_reply else 0,
                    proposal.interruption_score,
                    proposal.gate_verdict,
                    proposal.gate_reason,
                    proposal.delivery_status,
                    proposal.delivered_via,
                    now,
                    proposal.delivered_at,
                    proposal.id,
                ))
            else:
                cursor.execute("""
                    INSERT INTO proposals (
                        fingerprint, dossier_key, circle_type, slot_key, title,
                        trigger_evidence, homework_summary, homework_detail,
                        requires_user_reply, interruption_score, gate_verdict,
                        gate_reason, delivery_status, delivered_via,
                        created_at, updated_at, delivered_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    proposal.fingerprint,
                    proposal.dossier_key,
                    proposal.circle_type,
                    proposal.slot_key,
                    proposal.title,
                    proposal.trigger_evidence,
                    proposal.homework_summary,
                    proposal.homework_detail,
                    1 if proposal.requires_user_reply else 0,
                    proposal.interruption_score,
                    proposal.gate_verdict,
                    proposal.gate_reason,
                    proposal.delivery_status,
                    proposal.delivered_via,
                    proposal.created_at,
                    now,
                    proposal.delivered_at,
                ))
                proposal.id = cursor.lastrowid
            conn.commit()
        return proposal

    def get_proposal(self, id_or_fp: Any) -> Optional[Proposal]:
        with self._get_conn() as conn:
            cursor = conn.cursor()
            if isinstance(id_or_fp, int) or (isinstance(id_or_fp, str) and id_or_fp.isdigit()):
                cursor.execute("SELECT * FROM proposals WHERE id = ? OR fingerprint = ?", (int(id_or_fp), str(id_or_fp)))
            else:
                cursor.execute("SELECT * FROM proposals WHERE fingerprint = ? OR slot_key = ?", (str(id_or_fp), str(id_or_fp)))
            row = cursor.fetchone()
            return self._row_to_proposal(row) if row else None

    def list_proposals(
        self,
        dossier_key: Optional[str] = None,
        gate_verdict: Optional[str] = None,
        delivery_status: Optional[str] = None,
    ) -> List[Proposal]:
        query = "SELECT * FROM proposals WHERE 1=1"
        params: List[Any] = []
        if dossier_key:
            query += " AND LOWER(dossier_key) = LOWER(?)"
            params.append(dossier_key)
        if gate_verdict:
            query += " AND gate_verdict = ?"
            params.append(gate_verdict)
        if delivery_status:
            query += " AND delivery_status = ?"
            params.append(delivery_status)
        query += " ORDER BY id ASC"
        with self._get_conn() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return [self._row_to_proposal(r) for r in cursor.fetchall()]

    def mark_proposal_delivered(self, id_or_fp: Any, via: str = "cli") -> Optional[Proposal]:
        prop = self.get_proposal(id_or_fp)
        if not prop:
            return None
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        prop.delivery_status = "delivered"
        prop.delivered_via = via
        prop.delivered_at = now
        return self.save_proposal(prop, preserve_delivered=False)

    def dismiss_proposal(self, id_or_fp: Any, note: str = "") -> Optional[Proposal]:
        prop = self.get_proposal(id_or_fp)
        if not prop:
            return None
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        prop.delivery_status = "dismissed"
        prop.delivered_via = note or "manual_dismiss"
        prop.delivered_at = now
        return self.save_proposal(prop, preserve_delivered=False)

    def _row_to_proposal(self, row: sqlite3.Row) -> Proposal:
        return Proposal(
            id=row["id"],
            fingerprint=row["fingerprint"],
            dossier_key=row["dossier_key"],
            circle_type=row["circle_type"],
            slot_key=row["slot_key"],
            title=row["title"],
            trigger_evidence=row["trigger_evidence"] or "",
            homework_summary=row["homework_summary"],
            homework_detail=row["homework_detail"] or "",
            requires_user_reply=bool(row["requires_user_reply"]),
            interruption_score=float(row["interruption_score"] or 0.0),
            gate_verdict=row["gate_verdict"],
            gate_reason=row["gate_reason"] or "",
            delivery_status=row["delivery_status"],
            delivered_via=row["delivered_via"] or "",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            delivered_at=row["delivered_at"],
        )
