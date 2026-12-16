"""Config loading: rule constants (rules.yaml) and scope (scope.yaml).

Everything numeric is loaded as ``Decimal`` from strings, so no binary float ever touches a
rule constant.
"""

from __future__ import annotations

import os
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

REPO_ROOT = Path(__file__).resolve().parents[2]


def config_dir() -> Path:
    """Directory holding rules.yaml / gating.yaml / scope.yaml (``STLC_CONFIG_DIR`` overrides)."""
    return Path(os.environ.get("STLC_CONFIG_DIR", REPO_ROOT / "config"))


class Tier(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    min_score: int
    max_dti: Decimal
    apr: Decimal


class UnderwritingRules(BaseModel):
    model_config = ConfigDict(frozen=True)

    MIN_ANNUAL_INCOME: Decimal
    CREDIT_FLOOR: int
    DTI_HARD_CEILING: Decimal
    INCOME_MULTIPLE_CAP: Decimal
    COUNTER_OFFER_FLOOR: Decimal
    DEFAULT_TERM_MONTHS: int
    tiers: tuple[Tier, ...]


class ServicingRules(BaseModel):
    model_config = ConfigDict(frozen=True)

    CASH_ADVANCE_FEE_PCT: Decimal
    MIN_ADVANCE: Decimal
    PAYMENT_EQUAL_TO_INTEREST: Literal["accept", "reject", "unresolved"]
    # Off unless a spec version's overlay turns them on (EVER-30, D32).
    WHOLE_DOLLAR_ADVANCES: bool = False
    ONE_ADVANCE_PER_DAY: bool = False


class ConstantDependency(BaseModel):
    model_config = ConfigDict(frozen=True)

    patterns: tuple[str, ...] = ()


class Rules(BaseModel):
    """Spec-derived rule constants. The oracle's only input besides the case itself."""

    model_config = ConfigDict(frozen=True)

    underwriting: UnderwritingRules
    servicing: ServicingRules
    dependencies: dict[str, ConstantDependency] = Field(default_factory=dict)
    explicit_dependencies: dict[str, tuple[str, ...]] = Field(default_factory=dict)

    def constant(self, name: str) -> Decimal | int | str:
        """Look up a scalar constant by name in either section."""
        for section in (self.underwriting, self.servicing):
            if name in type(section).model_fields and name != "tiers":
                return getattr(section, name)
        raise KeyError(name)

    def with_overrides(self, overrides: dict[str, str]) -> Rules:
        """Return a copy with scalar constants replaced (used by impact analysis / demos)."""
        uw = self.underwriting.model_dump()
        sv = self.servicing.model_dump()
        for name, value in overrides.items():
            if name in uw and name != "tiers":
                uw[name] = value
            elif name in sv:
                sv[name] = value
            else:
                raise KeyError(f"unknown rule constant: {name}")
        return self.model_copy(
            update={
                "underwriting": UnderwritingRules.model_validate(uw),
                "servicing": ServicingRules.model_validate(sv),
            }
        )


def _parse_rules(raw: dict) -> Rules:
    deps_raw = dict(raw.get("dependencies") or {})
    explicit = deps_raw.pop("explicit", {}) or {}
    return Rules(
        underwriting=UnderwritingRules.model_validate(raw["underwriting"]),
        servicing=ServicingRules.model_validate(raw["servicing"]),
        dependencies={k: ConstantDependency.model_validate(v) for k, v in deps_raw.items()},
        explicit_dependencies={k: tuple(v) for k, v in explicit.items()},
    )


def load_rules(path: Path | None = None) -> Rules:
    """Load ``rules.yaml`` (default: the repo's config dir)."""
    path = path or config_dir() / "rules.yaml"
    return _parse_rules(yaml.safe_load(path.read_text(encoding="utf-8")))


@cache
def default_rules() -> Rules:
    """Cached published-constant rules."""
    return load_rules()


# Spec versions whose rules, cash-advance scenarios and criterion bindings differ from the
# published ones (D32). Any other version has no overlay and uses rules.yaml as it is.
SPEC_OVERLAYS = {"ever-30": "spec_ever-30.yaml"}


def spec_overlay(spec_version: str) -> dict[str, Any]:
    """The version's overlay, or ``{}``. A listed overlay that is missing raises: such a version
    must never fall back to the published rules."""
    name = SPEC_OVERLAYS.get(spec_version)
    return yaml.safe_load((config_dir() / name).read_text(encoding="utf-8")) if name else {}


def rules_for(spec_version: str) -> Rules:
    """The rule constants a spec version is tested against."""
    overlay = spec_overlay(spec_version)
    if not overlay:
        return default_rules()
    rules = default_rules().with_overrides(overlay["rules"])
    deps = {k: ConstantDependency.model_validate(v) for k, v in overlay["dependencies"].items()}
    return rules.model_copy(update={"dependencies": {**rules.dependencies, **deps}})


class ScopeGroup(BaseModel):
    reason: str
    ids: list[str]


class Scope(BaseModel):
    out_of_scope: dict[str, ScopeGroup] = Field(default_factory=dict)
    attestation: dict[str, str] = Field(default_factory=dict)  # requirement -> why (D8)

    def reason_for(self, req_id: str) -> str | None:
        """Out-of-scope reason for a requirement ID, or None if it is in scope."""
        for group in self.out_of_scope.values():
            if req_id in group.ids:
                return group.reason
        return None


def load_scope(path: Path | None = None) -> Scope:
    """Load ``scope.yaml``."""
    path = path or config_dir() / "scope.yaml"
    return Scope.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
