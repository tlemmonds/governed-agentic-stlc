"""Spec-derived deterministic oracle. No network, no LLM. The only source of expected values."""

from stlc.oracle.money import (
    AdvanceOutcome,
    LoanState,
    PaymentOutcome,
    Schedule,
    amortize,
    apply_payment,
    cash_advance,
    period_interest,
    to_cents,
)
from stlc.oracle.underwriting import (
    Application,
    UnderwritingResult,
    reachability,
    underwrite,
)

__all__ = [
    "AdvanceOutcome",
    "Application",
    "LoanState",
    "PaymentOutcome",
    "Schedule",
    "UnderwritingResult",
    "amortize",
    "apply_payment",
    "cash_advance",
    "period_interest",
    "reachability",
    "to_cents",
    "underwrite",
]
