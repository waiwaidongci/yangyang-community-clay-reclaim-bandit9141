"""Compatibility import surface for the per-bin quality drift review.

The canonical implementation lives in :mod:`service.domain.drift`; this module
re-exports its public API so callers/tests can import the feature under the
descriptive ``quality_drift`` name as well.
"""
from .drift import (  # noqa: F401
    ACTION,
    ACTION_ALIASES,
    ACTION_NAMES,
    DEFAULT_WINDOW_SECONDS,
    DUAL_CLAY_STOP_STREAK,
    RULE_NAME,
    RULE_VERSION,
    SINGLE_CLAY_STOP_STREAK,
    VERDICT_CONTINUE,
    VERDICT_OBSERVE,
    VERDICT_STOP,
    VERDICT_ZH,
    build_report,
    classify_bin,
    configure,
    evidence_rows,
    evaluate_review,
    parse_input,
    review,
    stopped_keys,
)

quality_drift_review = review
