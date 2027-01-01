"""Character-level OCR + Vision candidate reconciliation (re-exported by critical_fields.py)."""
from __future__ import annotations

from backend.critical_fields import (
    normalize_identifier_for_search,
    parse_date_preserve_raw,
    reconcile_field_candidates,
    validate_gstin_checksum,
)

__all__ = [
    "normalize_identifier_for_search",
    "parse_date_preserve_raw",
    "reconcile_field_candidates",
    "validate_gstin_checksum",
]

