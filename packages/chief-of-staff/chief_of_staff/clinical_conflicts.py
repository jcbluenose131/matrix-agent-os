"""Generalized Clinical Drug-Supplement Interaction & Chronopharmacology Engine.

Pure deterministic Python engine (0 LLM tokens) evaluating pharmacokinetic/pharmacodynamic
conflicts and time-slot separation requirements across active prescriptions and supplements,
using public FDA / UpToDate / AHA clinical pharmacology rules.

Zero personal patient data is embedded in this package; supply any structured regimen JSON.
"""
from __future__ import annotations

import dataclasses
from typing import Any


@dataclasses.dataclass(frozen=True)
class ClinicalRule:
    rule_id: str
    drugs: tuple[str, ...]
    supplements: tuple[str, ...]
    severity: str  # "CRITICAL" | "TIMING_CONFLICT" | "CAUTION" | "SYNERGY"
    min_separation_hours: float
    mechanism: str
    recommendation: str
    evidence_source: str


# Public evidence-based clinical pharmacology rules (FDA labels, AHA, UpToDate)
PUBLIC_CLINICAL_RULES: tuple[ClinicalRule, ...] = (
    ClinicalRule(
        rule_id="CLIN-001",
        drugs=("rosuvastatin", "atorvastatin", "simvastatin", "statin"),
        supplements=("red yeast rice", "monacolin k", "monacolin"),
        severity="CRITICAL",
        min_separation_hours=24.0,
        mechanism="Red yeast rice contains Monacolin K (chemically identical to lovastatin), causing additive HMG-CoA reductase inhibition and severe rhabdomyolysis risk.",
        recommendation="Contraindicated: discontinue red yeast rice immediately while on statin therapy.",
        evidence_source="FDA Drug Safety Warning / UpToDate",
    ),
    ClinicalRule(
        rule_id="CLIN-002",
        drugs=("rosuvastatin",),
        supplements=("magnesium hydroxide", "aluminum hydroxide", "antacid", "magnesium carbonate"),
        severity="TIMING_CONFLICT",
        min_separation_hours=2.5,
        mechanism="Co-administration of antacid magnesium/aluminum hydroxide reduces rosuvastatin plasma AUC by ~54%.",
        recommendation="Separate antacid magnesium salts from rosuvastatin by at least 2.5-3 hours.",
        evidence_source="FDA Crestor Prescribing Information Sec. 7.2",
    ),
    ClinicalRule(
        rule_id="CLIN-003",
        drugs=("levothyroxine", "thyroxine"),
        supplements=("calcium", "calcium carbonate", "iron", "ferrous sulfate"),
        severity="TIMING_CONFLICT",
        min_separation_hours=4.0,
        mechanism="Polyvalent cations (Ca2+, Fe2+) chelate levothyroxine in the GI tract and impair absorption.",
        recommendation="Separate levothyroxine and calcium/iron supplements by at least 4 hours.",
        evidence_source="ATA Guidelines / FDA Label",
    ),
    ClinicalRule(
        rule_id="CLIN-004",
        drugs=("warfarin",),
        supplements=("vitamin k", "vitamin k2", "mk-7", "ginkgo", "ginkgo biloba"),
        severity="CRITICAL",
        min_separation_hours=24.0,
        mechanism="Vitamin K directly antagonizes warfarin anticoagulation; ginkgo increases bleeding risk via PAF inhibition.",
        recommendation="Requires physician INR monitoring and dosage protocol review before co-administration.",
        evidence_source="CHEST Antithrombotic Guidelines",
    ),
    ClinicalRule(
        rule_id="CLIN-005",
        drugs=("rosuvastatin", "atorvastatin", "statin"),
        supplements=("coq10", "ubiquinone", "ubiquinol"),
        severity="SYNERGY",
        min_separation_hours=0.0,
        mechanism="Statins deplete endogenous CoQ10 via mevalonate pathway inhibition; supplementation supports mitochondrial energetics.",
        recommendation="Beneficial synergy; administer with a lipid-containing meal for optimal bioavailability.",
        evidence_source="JACC Clinical Pharmacology Review",
    ),
)


@dataclasses.dataclass(frozen=True)
class IngredientSpec:
    """Structured ingredient specification supporting undisclosed premix quantities."""

    name: str
    amount: float | None = None
    unit: str = "mg"
    undisclosed_dose: bool = False


VERIFIED_EVIDENCE_TYPES: frozenset[str] = frozenset(
    {"back_label_photo", "official_verbatim_label"}
)
UNVERIFIED_EVIDENCE_TYPES: frozenset[str] = frozenset(
    {"front_photo_only", "front_photo_plus_web_unverified", "web_summary", "unverified"}
)
PUBLIC_UL_LIMITS: dict[str, tuple[float, str]] = {
    "vitamin_c": (2000.0, "mg"),
    "vitamin_a": (3000.0, "mcg"),
    "vitamin_d": (4000.0, "IU"),
    "vitamin_e": (1000.0, "mg"),
    "vitamin_b6": (100.0, "mg"),
    "folic_acid": (1000.0, "mcg"),
    "zinc": (40.0, "mg"),
    "selenium": (400.0, "mcg"),
    "calcium": (2000.0, "mg"),
    "magnesium_supplemental": (350.0, "mg"),
}
HIGH_RISK_UNDISCLOSED_NUTRIENTS: frozenset[str] = frozenset(
    {"vitamin_c", "vitamin_a", "vitamin_k", "chromium", "curcumin", "green_tea_extract"}
)


@dataclasses.dataclass(frozen=True)
class RegimenItem:
    name: str
    kind: str  # "drug" | "supplement"
    hour_of_day: float  # 0.0 - 23.99 (e.g., 8.0 = 08:00, 22.5 = 22:30)
    ingredients: tuple[str, ...] = ()
    active_specs: tuple[IngredientSpec, ...] = ()
    full_ingredients: tuple[str, ...] = ()
    label_evidence_type: str = "back_label_photo"
    full_ingredients_verified: bool = True
    status: str = "active"  # "active" | "stock"

    def searchable_tokens(self) -> str:
        spec_names = [s.name for s in self.active_specs]
        return " ".join([self.name, *self.ingredients, *spec_names, *self.full_ingredients]).lower()


def validate_regimen_item(item: RegimenItem, *, allow_unverified: bool = False) -> RegimenItem:
    """Fail-closed Zero-Blind-Intake gate preventing LLM web-summary laundering.

    Rejects any supplement claiming `full_ingredients_verified=True` unless backed by
    `back_label_photo` or `official_verbatim_label` provenance and a non-empty verbatim
    ingredient list.
    """
    if item.kind != "supplement":
        return item

    ev = item.label_evidence_type.strip()
    if item.full_ingredients_verified:
        if ev not in VERIFIED_EVIDENCE_TYPES or not item.full_ingredients:
            if not allow_unverified:
                raise ValueError(
                    f"Zero-Blind-Intake violation for '{item.name}': cannot mark "
                    f"full_ingredients_verified=True with label_evidence_type='{ev}' "
                    f"or empty full_ingredients."
                )
            return dataclasses.replace(item, full_ingredients_verified=False)
        return item

    if not allow_unverified:
        raise ValueError(
            f"Zero-Blind-Intake violation for '{item.name}': unverified supplement "
            "requires explicit allow_unverified=True quarantine."
        )
    return item


def _circular_hour_gap(h1: float, h2: float) -> float:
    diff = abs((h1 % 24.0) - (h2 % 24.0))
    return min(diff, 24.0 - diff)


class ClinicalConflictEngine:
    """Deterministic chronopharmacology & intake-integrity evaluator for Chief-of-Staff hydration."""

    def __init__(self, rules: tuple[ClinicalRule, ...] = PUBLIC_CLINICAL_RULES) -> None:
        self.rules = rules

    def audit_intake_integrity(self, items: list[RegimenItem]) -> list[dict[str, Any]]:
        """Audit BOTH active and stocked supplements for unverified labels and undisclosed doses."""
        alerts: list[dict[str, Any]] = []
        for item in items:
            if item.kind != "supplement":
                continue
            ev = item.label_evidence_type.strip()
            if (not item.full_ingredients_verified) or (ev in UNVERIFIED_EVIDENCE_TYPES):
                alerts.append(
                    {
                        "rule_id": "INTAKE-001",
                        "item": item.name,
                        "scope": item.status,
                        "status": "VIOLATION_UNVERIFIED_LABEL",
                        "alert_tier": 1,
                        "evidence_type": ev,
                        "mechanism": (
                            f"Supplement '{item.name}' ({item.status}) lacks physical back-label or "
                            f"official verbatim verification (evidence='{ev}'); web summaries frequently "
                            "omit hidden premixes and excipients."
                        ),
                        "recommendation": "Inspect physical back-label ingredient table before clearing safety gate.",
                    }
                )
            undisclosed = [
                spec.name
                for spec in item.active_specs
                if spec.amount is None or spec.undisclosed_dose
            ]
            if undisclosed:
                high_risk = [n for n in undisclosed if n.lower() in HIGH_RISK_UNDISCLOSED_NUTRIENTS]
                alerts.append(
                    {
                        "rule_id": "INTAKE-002",
                        "item": item.name,
                        "scope": item.status,
                        "status": "VIOLATION_UNDISCLOSED_DOSE",
                        "alert_tier": 1,
                        "undisclosed_ingredients": undisclosed,
                        "high_risk_hits": high_risk,
                        "mechanism": (
                            f"Supplement '{item.name}' discloses {len(undisclosed)} active ingredient(s) "
                            f"without numeric quantities ({', '.join(undisclosed)}); cumulative UL totals "
                            "represent only a lower bound."
                        ),
                        "recommendation": "Avoid stacking with high-dose overlapping supplements until exact dosage is verified.",
                    }
                )
        return alerts

    def evaluate_ul_exposure(
        self,
        items: list[RegimenItem],
        *,
        upper_limits: dict[str, tuple[float, str]] | None = None,
    ) -> dict[str, Any]:
        """Compute cumulative UL exposure while refusing to silently drop undisclosed-dose ingredients."""
        limits = upper_limits or PUBLIC_UL_LIMITS
        totals: dict[str, float] = {}
        undisclosed: dict[str, list[str]] = {}
        warnings: list[dict[str, Any]] = []

        for item in items:
            if item.kind != "supplement" or item.status != "active":
                continue
            for spec in item.active_specs:
                key = spec.name.lower().strip()
                if spec.amount is None or spec.undisclosed_dose:
                    undisclosed.setdefault(key, []).append(item.name)
                    continue
                totals[key] = totals.get(key, 0.0) + float(spec.amount)

        for key, (ul_val, unit) in limits.items():
            known = totals.get(key, 0.0)
            u_srcs = undisclosed.get(key, [])
            if known > ul_val:
                warnings.append(
                    {
                        "nutrient": key,
                        "type": "UL_EXCEEDED",
                        "known_total": known,
                        "ul": ul_val,
                        "unit": unit,
                        "undisclosed_sources": u_srcs,
                    }
                )
            elif u_srcs:
                warnings.append(
                    {
                        "nutrient": key,
                        "type": "UNDISCLOSED_DOSE_WARNING",
                        "known_total": known,
                        "ul": ul_val,
                        "unit": unit,
                        "undisclosed_sources": u_srcs,
                    }
                )

        for key, u_srcs in undisclosed.items():
            if key not in limits and key in HIGH_RISK_UNDISCLOSED_NUTRIENTS:
                warnings.append(
                    {
                        "nutrient": key,
                        "type": "UNDISCLOSED_HIGH_RISK_NUTRIENT",
                        "known_total": totals.get(key, 0.0),
                        "ul": None,
                        "unit": "",
                        "undisclosed_sources": u_srcs,
                    }
                )

        integrity_alerts = self.audit_intake_integrity(items)
        return {
            "known_totals": totals,
            "undisclosed_nutrients": undisclosed,
            "warnings": warnings,
            "integrity_alerts": integrity_alerts,
            "is_complete_audit": (len(undisclosed) == 0 and len(integrity_alerts) == 0),
        }

    def evaluate_regimen(self, items: list[RegimenItem]) -> list[dict[str, Any]]:
        drugs = [i for i in items if i.kind == "drug" and i.status == "active"]
        supplements = [i for i in items if i.kind == "supplement" and i.status == "active"]
        findings: list[dict[str, Any]] = []

        for rule in self.rules:
            matched_drugs = [
                d for d in drugs if any(kw in d.searchable_tokens() for kw in rule.drugs)
            ]
            matched_sups = [
                s for s in supplements if any(kw in s.searchable_tokens() for kw in rule.supplements)
            ]
            if not matched_drugs or not matched_sups:
                continue

            for d in matched_drugs:
                for s in matched_sups:
                    gap_h = round(_circular_hour_gap(d.hour_of_day, s.hour_of_day), 2)
                    if rule.severity == "CRITICAL":
                        status = "VIOLATION_CRITICAL"
                        tier = 1
                    elif rule.severity == "TIMING_CONFLICT":
                        if gap_h < rule.min_separation_hours:
                            status = "VIOLATION_TIMING"
                            tier = 1
                        else:
                            status = "SEPARATED_SAFE"
                            tier = 0
                    else:
                        status = "BENEFICIAL_SYNERGY"
                        tier = 0

                    findings.append(
                        {
                            "rule_id": rule.rule_id,
                            "drug": d.name,
                            "supplement": s.name,
                            "status": status,
                            "alert_tier": tier,
                            "hour_gap": gap_h,
                            "required_gap_hours": rule.min_separation_hours,
                            "mechanism": rule.mechanism,
                            "recommendation": rule.recommendation,
                            "evidence_source": rule.evidence_source,
                        }
                    )
        return findings
