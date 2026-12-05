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
class RegimenItem:
    name: str
    kind: str  # "drug" | "supplement"
    hour_of_day: float  # 0.0 - 23.99 (e.g., 8.0 = 08:00, 22.5 = 22:30)
    ingredients: tuple[str, ...] = ()

    def searchable_tokens(self) -> str:
        return " ".join([self.name, *self.ingredients]).lower()


def _circular_hour_gap(h1: float, h2: float) -> float:
    diff = abs((h1 % 24.0) - (h2 % 24.0))
    return min(diff, 24.0 - diff)


class ClinicalConflictEngine:
    """Deterministic chronopharmacology evaluator emitting structured alerts for Chief-of-Staff hydration."""

    def __init__(self, rules: tuple[ClinicalRule, ...] = PUBLIC_CLINICAL_RULES) -> None:
        self.rules = rules

    def evaluate_regimen(self, items: list[RegimenItem]) -> list[dict[str, Any]]:
        drugs = [i for i in items if i.kind == "drug"]
        supplements = [i for i in items if i.kind == "supplement"]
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
