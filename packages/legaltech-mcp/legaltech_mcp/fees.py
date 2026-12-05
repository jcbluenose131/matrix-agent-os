"""Statutory Civil Court Fee Calculator (Taiwan Code of Civil Procedure Art. 77-13 / 77-16)."""
from __future__ import annotations

import math
from typing import Any


def calculate_civil_court_fee(claim_amount: float, instance: int = 1) -> dict[str, Any]:
    """Compute progressive court filing fees & procedural track for a civil claim (TWD)."""
    if claim_amount <= 0:
        return {
            "claim_amount": 0,
            "first_instance_fee": 1000,
            "appeal_fee": 1500,
            "current_instance_fee": 1000,
            "procedure_type": "summary",
            "legal_basis": "Code of Civil Procedure Art. 77-13",
        }

    if claim_amount <= 100_000:
        procedure = "small_claim"
    elif claim_amount <= 500_000:
        procedure = "summary"
    else:
        procedure = "ordinary"

    units = math.ceil(claim_amount / 10_000.0)
    if claim_amount <= 100_000:
        fee_1st = 1000
    elif claim_amount <= 1_000_000:
        fee_1st = 1000 + (units - 10) * 100
    elif claim_amount <= 10_000_000:
        fee_1st = 10_000 + (units - 100) * 90
    elif claim_amount <= 100_000_000:
        fee_1st = 91_000 + (units - 1000) * 80
    else:
        fee_1st = 811_000 + (units - 10_000) * 70

    fee_appeal = math.floor(fee_1st * 1.5)
    return {
        "claim_amount": claim_amount,
        "instance": instance,
        "first_instance_fee": fee_1st,
        "appeal_fee": fee_appeal,
        "current_instance_fee": fee_1st if instance == 1 else fee_appeal,
        "procedure_type": procedure,
        "legal_basis": "Code of Civil Procedure Art. 77-13, Art. 77-16",
    }
