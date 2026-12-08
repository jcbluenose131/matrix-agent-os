"""End-to-end cross-module hydration tests: Clinical Conflict Engine -> Deadline Radar -> 4-Gate Editorial Filter."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from chief_of_staff.clinical_conflicts import (
    ClinicalConflictEngine,
    IngredientSpec,
    RegimenItem,
    validate_regimen_item,
)
from chief_of_staff.models import Loop, Proposal, Trip
from chief_of_staff.radar_and_gatekeeper import DeadlineRadar, EditorialGatekeeper, VaultConflictWatchdog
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


def test_vault_conflict_watchdog_filename_only_and_gatekeeper_exemption(tmp_path: Path) -> None:
    vault_dir = tmp_path / "vault_sync"
    vault_dir.mkdir()
    (vault_dir / "vault.kdbx").write_bytes(b"\x03\xd9\xa2\x9a\x00" * 4)

    watchdog = VaultConflictWatchdog(vault_dir, primary_filename="vault.kdbx")
    # Clean state -> zero alerts
    assert watchdog.scan(now=datetime(2026, 12, 8, 8, 0)) == []

    # Simulate a NAS/cloud dual-write conflict copy
    (vault_dir / "vault_Phone_Conflict.kdbx").write_bytes(b"opaque-ciphertext")
    alerts = watchdog.scan(now=datetime(2026, 12, 8, 8, 0))
    assert len(alerts) == 1
    assert alerts[0].tier == 1
    assert alerts[0].category == "vault_conflict"
    assert "vault_Phone_Conflict.kdbx" in alerts[0].summary

    # Verify VAULT_CONFLICT bypasses EditorialGatekeeper anti-nag filter
    store = SecretaryStore(db_path=str(tmp_path / "cos_vault.db"))
    gk = EditorialGatekeeper(store=store)
    prop = Proposal(
        fingerprint=gk.make_fingerprint("vault:vault.kdbx", "Sync conflict"),
        dossier_key="security",
        circle_type="VAULT_CONFLICT",
        title="Encrypted vault sync conflict copy detected",
        requires_user_reply=True,
        interruption_score=0.4,
    )
    assert gk.evaluate(prop).gate_verdict == "PROACTIVE_SHIELD"


def test_deadline_radar_integrates_vault_conflict_watchdog(tmp_path: Path) -> None:
    vault_dir = tmp_path / "vault_sync"
    vault_dir.mkdir()
    (vault_dir / "vault.kdbx").write_bytes(b"primary")
    (vault_dir / "vault (1).kdbx").write_bytes(b"conflict-1")
    (vault_dir / "vault (2).kdbx").write_bytes(b"conflict-2")

    store = SecretaryStore(db_path=str(tmp_path / "cos_radar.db"))
    radar = DeadlineRadar(
        store=store,
        vault_watchdog=VaultConflictWatchdog(vault_dir, primary_filename="vault.kdbx"),
    )
    cards = radar.scan(now=datetime(2026, 12, 8, 9, 0))
    conflict_cards = [c for c in cards if c.category == "vault_conflict"]
    assert len(conflict_cards) == 1
    assert "2 conflict copy(ies)" in conflict_cards[0].title


def test_zero_blind_intake_gate_blocks_web_summary_laundering() -> None:
    """Fail-closed gate must reject verified=True when backed only by a web summary."""
    laundered = RegimenItem(
        name="Synthetic Creatine Blend",
        kind="supplement",
        hour_of_day=13.0,
        full_ingredients=("creatine monohydrate",),
        label_evidence_type="web_summary",
        full_ingredients_verified=True,
    )
    with pytest.raises(ValueError, match="Zero-Blind-Intake"):
        validate_regimen_item(laundered)

    # Explicit quarantine downgrades verified flag instead of silently accepting it
    quarantined = validate_regimen_item(laundered, allow_unverified=True)
    assert quarantined.full_ingredients_verified is False

    # Physical back-label photo with verbatim ingredient list passes cleanly
    verified = validate_regimen_item(
        RegimenItem(
            name="Synthetic Pure Creatine",
            kind="supplement",
            hour_of_day=13.0,
            full_ingredients=("Creatine Monohydrate 5000mg",),
            label_evidence_type="back_label_photo",
            full_ingredients_verified=True,
        )
    )
    assert verified.full_ingredients_verified is True


def test_undisclosed_premix_ul_audit_and_radar_hydration(tmp_path: Path) -> None:
    """Undisclosed premix doses (amount=None) must never be silently skipped or produce a false green audit."""
    engine = ClinicalConflictEngine()
    regimen = [
        RegimenItem(
            name="Synthetic Creatine + Undisclosed Vitamin Premix",
            kind="supplement",
            hour_of_day=13.0,
            status="active",
            label_evidence_type="front_photo_only",
            full_ingredients_verified=False,
            active_specs=(
                IngredientSpec("creatine", 5000.0, "mg"),
                IngredientSpec("vitamin_c", None, "mg", undisclosed_dose=True),
                IngredientSpec("vitamin_a", None, "mcg", undisclosed_dose=True),
                IngredientSpec("vitamin_k", None, "mcg", undisclosed_dose=True),
            ),
        ),
        RegimenItem(
            name="Synthetic Sealed Backup Tub",
            kind="supplement",
            hour_of_day=13.0,
            status="stock",
            label_evidence_type="web_summary",
            full_ingredients_verified=False,
            active_specs=(IngredientSpec("creatine", 5000.0, "mg"),),
        ),
    ]

    ul_report = engine.evaluate_ul_exposure(regimen)
    assert ul_report["is_complete_audit"] is False
    assert "vitamin_c" in ul_report["undisclosed_nutrients"]
    assert "vitamin_k" in ul_report["undisclosed_nutrients"]
    warning_types = {(w["nutrient"], w["type"]) for w in ul_report["warnings"]}
    assert ("vitamin_c", "UNDISCLOSED_DOSE_WARNING") in warning_types
    assert ("vitamin_k", "UNDISCLOSED_HIGH_RISK_NUTRIENT") in warning_types

    # Both active (unverified + undisclosed) and stock (unverified) must hydrate as Tier-1 radar cards
    store = SecretaryStore(db_path=str(tmp_path / "cos_intake.db"))
    radar = DeadlineRadar(store=store)
    cards = radar.scan(now=datetime(2026, 12, 8, 14, 0), regimen=regimen)
    intake_cards = [c for c in cards if c.source_ref.startswith("clinical:INTAKE-")]
    assert len(intake_cards) == 3
    assert all(c.tier == 1 and c.category == "clinical_safety" for c in intake_cards)
