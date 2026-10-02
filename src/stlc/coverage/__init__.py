"""Combinatorial coverage: parameter model, engines (Covaric + fallback), gap-fill loop."""

from stlc.coverage.engine import (
    CoverageEngine,
    CoverageReport,
    GapFillResult,
    gap_fill,
    get_engine,
    write_coverage_artifacts,
)
from stlc.coverage.model import Case, ParameterModel, load_model

__all__ = [
    "Case",
    "CoverageEngine",
    "CoverageReport",
    "GapFillResult",
    "ParameterModel",
    "gap_fill",
    "get_engine",
    "load_model",
    "write_coverage_artifacts",
]
