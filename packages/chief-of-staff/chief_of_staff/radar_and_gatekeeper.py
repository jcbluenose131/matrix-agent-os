"""Deterministic Deadline Radar, 4-Gate Editorial Filter & Cross-Module Clinical Hydration.

Demonstrates zero-LLM-token cross-module orchestration:
  1. `ClinicalConflictEngine` evaluates a daily regimen and emits Tier-1 interaction/timing violations.
  2. `HealthHydrationConnector` converts clinical alerts into structured `Proposal` / `DeadlineCard` objects.
  3. `DeadlineRadar` scans SQLite loops, trips (timeline-anchored dormancy > 90d), and hydrated alerts.
  4. `ProposalGatekeeper` applies the 4-Gate Editorial Filter (Freshness, Anti-Nag Dedup, Taboo,
     Interruption Value > Cost) with an explicit Deadline/Clinical Safety Exemption so critical
     alerts bypass anti-nag suppression while noisy low-value nudges are silently cached.
"""
from __future__ import annotations

import dataclasses
import hashlib
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from chief_of_staff.clinical_conflicts import ClinicalConflictEngine, RegimenItem
from chief_of_staff.models import Loop, Proposal, Trip
from chief_of_staff.store import SecretaryStore


@dataclasses.dataclass
class DeadlineCard:
    card_id: str
    tier: int  # 1 = urgent / clinical safety / <=72h; 2 = upcoming <=7d
    category: str  # "loop" | "trip" | "clinical_safety"
    title: str
    deadline_str: str
    time_status: str  # "overdue" | "today" | "imminent_72h" | "upcoming_7d" | "immediate"
    summary: str
    suggested_action: str
    source_ref: str


class HealthHydrationConnector:
    """Bridges the ClinicalConflictEngine into Chief-of-Staff deterministic alerts."""

    def __init__(self, engine: ClinicalConflictEngine | None = None) -> None:
        self.engine = engine or ClinicalConflictEngine()

    def collect_alerts(self, regimen: list[RegimenItem]) -> list[DeadlineCard]:
        findings = self.engine.evaluate_regimen(regimen)
        cards: list[DeadlineCard] = []
        for f in findings:
            if f["alert_tier"] != 1:
                continue
            cid = f"clinical:{f['rule_id']}:{f['drug']}:{f['supplement']}"
            cards.append(
                DeadlineCard(
                    card_id=cid,
                    tier=1,
                    category="clinical_safety",
                    title=f"Clinical Interaction Alert: {f['drug']} x {f['supplement']} ({f['status']})",
                    deadline_str="IMMEDIATE",
                    time_status="immediate",
                    summary=f"{f['mechanism']} (current separation: {f['hour_gap']}h, required: {f['required_gap_hours']}h).",
                    suggested_action=f["recommendation"],
                    source_ref=f"clinical:{f['rule_id']}",
                )
            )
        for alert in self.engine.audit_intake_integrity(regimen):
            cid = f"clinical:{alert['rule_id']}:{alert['scope']}:{alert['item']}"
            cards.append(
                DeadlineCard(
                    card_id=cid,
                    tier=1,
                    category="clinical_safety",
                    title=f"Intake Integrity Alert: {alert['item']} ({alert['status']})",
                    deadline_str="IMMEDIATE",
                    time_status="immediate",
                    summary=alert["mechanism"],
                    suggested_action=alert["recommendation"],
                    source_ref=f"clinical:{alert['rule_id']}",
                )
            )
        return cards


class VaultConflictWatchdog:
    """Filename-only zero-knowledge watchdog detecting cloud/NAS sync conflict copies for encrypted vaults.

    Strictly inspects directory filenames via `os.listdir` — NEVER opens, reads, or decrypts
    vault contents. Any matching extension other than `primary_filename` raises a Tier-1 alert.
    """

    def __init__(
        self,
        vault_dir: str | Path,
        *,
        primary_filename: str = "vault.kdbx",
        extensions: tuple[str, ...] = (".kdbx",),
    ) -> None:
        self.vault_dir = Path(vault_dir)
        self.primary_filename = primary_filename
        self.extensions = tuple(ext.lower() for ext in extensions)

    def scan(self, *, now: datetime | None = None) -> list[DeadlineCard]:
        if not self.vault_dir.is_dir():
            return []
        try:
            entries = sorted(
                fn for fn in os.listdir(self.vault_dir)
                if any(fn.lower().endswith(ext) for ext in self.extensions)
            )
        except OSError:
            return []
        conflicts = [fn for fn in entries if fn != self.primary_filename]
        if not conflicts:
            return []
        ref = now or datetime.now()
        preview = ", ".join(conflicts[:5])
        if len(conflicts) > 5:
            preview += f" (+{len(conflicts) - 5} more)"
        return [
            DeadlineCard(
                card_id="vault_sync_conflict_alert",
                tier=1,
                category="vault_conflict",
                title=f"Encrypted Vault Sync Conflict: {len(conflicts)} conflict copy(ies) detected",
                deadline_str=ref.strftime("%Y-%m-%d"),
                time_status="today",
                summary=f"Detected sync conflict copies alongside {self.primary_filename}: {preview}.",
                suggested_action=f"Open {self.primary_filename} in KeePassXC -> Database -> Merge from Database -> save and remove conflict copy.",
                source_ref=f"vault:{self.primary_filename}",
            )
        ]


class DeadlineRadar:
    """Zero-token deterministic horizon scanner across Loops, Trips, and hydrated Connectors."""

    def __init__(
        self,
        store: SecretaryStore,
        health_connector: HealthHydrationConnector | None = None,
        vault_watchdog: VaultConflictWatchdog | None = None,
    ) -> None:
        self.store = store
        self.health_connector = health_connector or HealthHydrationConnector()
        self.vault_watchdog = vault_watchdog

    def scan(
        self,
        *,
        now: datetime | None = None,
        regimen: list[RegimenItem] | None = None,
    ) -> list[DeadlineCard]:
        ref = now or datetime.now()
        cards: list[DeadlineCard] = []

        # 1. Hydrate cross-module clinical safety alerts
        if regimen:
            cards.extend(self.health_connector.collect_alerts(regimen))

        # 1.5. Zero-knowledge filename-only encrypted vault conflict watchdog
        if self.vault_watchdog is not None:
            cards.extend(self.vault_watchdog.scan(now=ref))

        # 2. Scan active SQLite loops with due_date / hard_deadline
        for loop in self.store.list_loops(status="open"):
            dl_raw = loop.hard_deadline or loop.due_date
            if not dl_raw:
                continue
            dt = self._parse_dt(dl_raw)
            if dt is None:
                continue
            hours_left = (dt - ref).total_seconds() / 3600.0
            if hours_left < 0:
                tier, status = 1, "overdue"
            elif hours_left <= 72:
                tier, status = 1, "imminent_72h"
            elif hours_left <= 168:
                tier, status = 2, "upcoming_7d"
            else:
                continue
            cards.append(
                DeadlineCard(
                    card_id=f"loop:{loop.id}",
                    tier=tier,
                    category="loop",
                    title=loop.title,
                    deadline_str=dl_raw,
                    time_status=status,
                    summary=loop.detail or loop.title,
                    suggested_action=f"Complete or reschedule before {dl_raw}.",
                    source_ref=f"loop:{loop.id}",
                )
            )

        # 3. Scan trips — strictly honoring >90d dormancy (zero noise!)
        for trip in self.store.list_trips():
            stage = trip.lifecycle_stage(today=ref)
            if stage != "imminent":
                continue
            cards.append(
                DeadlineCard(
                    card_id=f"trip:{trip.id}",
                    tier=1,
                    category="trip",
                    title=f"Imminent Trip: {trip.name} ({trip.destination})",
                    deadline_str=trip.start_date or "",
                    time_status="imminent_72h",
                    summary=f"Lifecycle stage={stage}, start={trip.start_date}",
                    suggested_action="Verify travel documents, flights, and itinerary readiness.",
                    source_ref=f"trip:{trip.id}",
                )
            )

        cards.sort(key=lambda c: (c.tier, c.card_id))
        return cards

    @staticmethod
    def _parse_dt(raw: str) -> datetime | None:
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw.strip()[:16], fmt)
            except ValueError:
                continue
        return None


class EditorialGatekeeper:
    """4-Gate Editorial Filter preventing notification fatigue while protecting critical deadlines."""

    def __init__(
        self,
        store: SecretaryStore,
        *,
        paused_topics: tuple[str, ...] = (),
        min_interruption_score: float = 0.72,
    ) -> None:
        self.store = store
        self.paused_topics = tuple(t.lower() for t in paused_topics)
        self.min_interruption_score = min_interruption_score

    @staticmethod
    def make_fingerprint(source_ref: str, title: str) -> str:
        return hashlib.sha256(f"{source_ref}|{title}".encode("utf-8")).hexdigest()[:16]

    def evaluate(self, proposal: Proposal, *, deprecated_evidence: set[str] | None = None) -> Proposal:
        combined = f"{proposal.title} {proposal.trigger_evidence} {proposal.homework_summary}".lower()

        # Gate 3: Taboo / paused topic suppression
        for topic in self.paused_topics:
            if topic and topic in combined:
                proposal.gate_verdict = "BLOCKED_TABOO"
                proposal.delivery_status = "dismissed"
                proposal.gate_reason = f"Matched paused topic: {topic}"
                return proposal

        # Gate 1: Freshness check against deprecated facts
        if deprecated_evidence and proposal.trigger_evidence in deprecated_evidence:
            proposal.gate_verdict = "BLOCKED_STALE"
            proposal.delivery_status = "dismissed"
            proposal.gate_reason = "Trigger evidence has been deprecated."
            return proposal

        # Gate 2: Fingerprint deduplication
        existing = self.store.get_proposal(proposal.fingerprint)
        if existing and existing.delivery_status in ("delivered", "dismissed"):
            proposal.gate_verdict = existing.gate_verdict
            proposal.delivery_status = existing.delivery_status
            proposal.gate_reason = "Already delivered/dismissed; suppressed duplicate."
            return proposal

        # Gate 2.5: Hard Deadline, Clinical Safety & Vault Conflict Exemption
        if proposal.circle_type in ("DEADLINE_ALERT", "DEADLINE_OVERDUE", "CLINICAL_SAFETY", "VAULT_CONFLICT"):
            proposal.gate_verdict = "PROACTIVE_SHIELD"
            proposal.delivery_status = "pending"
            proposal.gate_reason = "Safety/deadline exemption approved for immediate delivery."
            return proposal

        # Gate 2 (Anti-Nag): Never nag on pending user decisions
        if proposal.requires_user_reply:
            proposal.gate_verdict = "SILENT_PREWORK"
            proposal.delivery_status = "cached_silent"
            proposal.gate_reason = "Requires user decision; cached silently to avoid nagging."
            return proposal

        # Gate 4: Interruption value > cost threshold
        if proposal.interruption_score >= self.min_interruption_score:
            proposal.gate_verdict = "PROACTIVE_SHIELD"
            proposal.delivery_status = "pending"
            proposal.gate_reason = f"High-value zero-decision alert ({proposal.interruption_score:.2f})."
        else:
            proposal.gate_verdict = "SILENT_PREWORK"
            proposal.delivery_status = "cached_silent"
            proposal.gate_reason = f"Below interruption threshold ({proposal.interruption_score:.2f})."
        return proposal


__all__ = [
    "DeadlineCard",
    "DeadlineRadar",
    "EditorialGatekeeper",
    "HealthHydrationConnector",
    "Loop",
    "Proposal",
    "RegimenItem",
    "Trip",
    "VaultConflictWatchdog",
]
