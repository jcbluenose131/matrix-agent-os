"""End-to-end cross-module hydration tests: Clinical Conflict Engine -> Deadline Radar -> 4-Gate Editorial Filter."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from chief_of_staff.clinical_conflicts import ClinicalConflictEngine, RegimenItem
from chief_of_staff.models import Loop, Proposal, Trip
from chief_of_staff.radar_and_gatekeeper import DeadlineRadar, EditorialGatekeeper
from chief_of_staff.store import SecretaryStore


def test_clinical_conflict_timing_and_critical_detection() -> None:
    engine = ClinicalConflictEngine()
    # Synthetic demo patient schedule:
    # - Rosuvastatin at 23:00
    # - Magnesium Hydroxide Antacid at 22:30 (only 0.5h gap -> VIOLATION_TIMING!)
    # - CoQ10 at 14:00 (-> BENEFICIAL_SYNERGY)
    regimen = [
        RegimenItem(name="Rosuvastatin 10mg", kind="drug", hour_of_day=23.0),
        RegimenItem(name="Antacid Magnesium", kind="supplement", hour_of_day=22.5, ingredients=("magnesium hydroxide",)),
        RegimenItem(name="CoQ10 50mg", kind="supplement", hour_of_day=14.0, ingredients=("ubiquinol",)),
    ]
    findings = engine.evaluate_regimen(regimen)
    by_rule = {f["rule_id"]: f for f in findings}
    assert by_rule["CLIN-002"]["status"] == "VIOLATION_TIMING"
    assert by_rule["CLIN-002"]["alert_tier"] == 1
    assert by_rule["CLIN-005"]["status"] == "BENEFICIAL_SYNERGY"

    # Separate magnesium to 18:30 (4.5h gap >= 2.5h required -> SEPARATED_SAFE)
    safe_regimen = [
        RegimenItem(name="Rosuvastatin 10mg", kind="drug", hour_of_day=23.0),
        RegimenItem(name="Antacid Magnesium", kind="supplement", hour_of_day=18.5, ingredients=("magnesium hydroxide",)),
    ]
    safe_findings = engine.evaluate_regimen(safe_regimen)
    assert safe_findings[0]["status"] == "SEPARATED_SAFE"
    assert safe_findings[0]["alert_tier"] == 0


def test_cross_module_hydration_dormancy_and_4_gate_editorial_filter(tmp_path: Path) -> None:
    store = SecretaryStore(db_path=str(tmp_path / "cos.db"))
    now = datetime(2026, 12, 6, 9, 0)

    # Active urgent loop due in 24h
    store.create_loop(Loop(kind="deadline", title="File quarterly compliance report", due_date="2026-12-07"))
    # Far-horizon trip (>90 days away) MUST remain dormant (0 noise)
    store.create_trip(name="Tokyo Conference", destination="Tokyo", start_date="2027-06-15", status="planning")
    # Imminent trip (2 days away) MUST surface as Tier 1
    store.create_trip(name="Taipei Board Review", destination="Taipei", start_date="2026-12-08", status="confirmed")

    # Synthetic clinical timing violation hydrated directly into DeadlineRadar
    regimen = [
        RegimenItem(name="Levothyroxine 50mcg", kind="drug", hour_of_day=7.0),
        RegimenItem(name="Calcium Carbonate", kind="supplement", hour_of_day=8.0, ingredients=("calcium",)),
    ]
    radar = DeadlineRadar(store=store)
    cards = radar.scan(now=now, regimen=regimen)
    categories = [c.category for c in cards]
    assert "clinical_safety" in categories
    assert "loop" in categories
    assert "trip" in categories
    # Ensure far-horizon trip was suppressed by >90d dormancy rule
    assert not any("Tokyo Conference" in c.title for c in cards)

    # 4-Gate Editorial Filter verification
    gk = EditorialGatekeeper(store=store, paused_topics=("promo sale",), min_interruption_score=0.72)

    # 1. Clinical safety alert bypasses anti-nag filter
    p_clinical = Proposal(
        fingerprint=gk.make_fingerprint("clinical:CLIN-003", "Timing conflict"),
        dossier_key="health",
        circle_type="CLINICAL_SAFETY",
        title="Levothyroxine x Calcium separation violation",
        requires_user_reply=True,
        interruption_score=0.5,
    )
    assert gk.evaluate(p_clinical).gate_verdict == "PROACTIVE_SHIELD"

    # 2. Non-urgent pending user decision is cached silently (anti-nag)
    p_nag = Proposal(
        fingerprint=gk.make_fingerprint("trip:1", "Flight price check"),
        dossier_key="trip",
        circle_type="PREWORK",
        title="Updated flight quotes",
        requires_user_reply=True,
        interruption_score=0.9,
    )
    assert gk.evaluate(p_nag).gate_verdict == "SILENT_PREWORK"

    # 3. Taboo paused topic is blocked
    p_taboo = Proposal(
        fingerprint=gk.make_fingerprint("promo:1", "Flash promo sale"),
        dossier_key="shopping",
        circle_type="PREWORK",
        title="Flash promo sale detected",
        interruption_score=0.95,
    )
    assert gk.evaluate(p_taboo).gate_verdict == "BLOCKED_TABOO"
