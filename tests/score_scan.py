"""Compare saved rows with a private, manually transcribed reference. No provider calls."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import db
from backend.validation import ROW_AMOUNTS, to_decimal


def matches(field, expected, actual):
    if expected is None or actual is None:
        return expected == actual
    if field in ROW_AMOUNTS:
        target = to_decimal(expected)
        return target is not None and target == to_decimal(actual)
    return str(expected).strip().casefold() == str(actual).strip().casefold()


def score(reference, rows):
    """Match by photo and printed serial. Repeated serials are ambiguous, never pick the best."""
    indexed = defaultdict(list)
    for row in rows:
        if row["sha256"] in reference:
            indexed[row["sha256"], row["row_number"]].append(row)
    expected = Counter()
    correct = Counter()
    count = exact = ambiguous = missing = 0
    for digest, products in reference.items():
        for serial, fields in products.items():
            candidates = indexed.pop((digest, int(serial)), [])
            count += 1
            missing += not candidates
            ambiguous += len(candidates) > 1
            all_match = len(candidates) == 1
            for field, target in fields.items():
                expected[field] += 1
                ok = len(candidates) == 1 and matches(field, target, candidates[0].get(field))
                correct[field] += ok
                all_match &= ok
            exact += all_match
    return dict(expected_rows=count, matched_all_scored_fields=exact, missing_serials=missing,
                ambiguous_serials=ambiguous, unexpected_rows=sum(map(len, indexed.values())),
                fields={field: dict(matched=correct[field], expected=n) for field, n in expected.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", help="Saved scan session ID")
    parser.add_argument("reference", type=Path, help="JSON keyed by original SHA-256, then printed serial")
    args = parser.parse_args()
    reference = json.loads(args.reference.read_text())
    with sqlite3.connect(db.get_db_path().as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        photos = {r[0] for r in conn.execute("SELECT sha256 FROM uploaded_photos WHERE session_id=?", (args.session,))}
        if not photos or not photos.issubset(reference):
            parser.error("Session missing or reference does not cover every uploaded photo.")
        rows = [dict(r) for r in conn.execute("""
            SELECT p.sha256, m.* FROM medicine_items m JOIN uploaded_photos p ON p.id=m.source_photo_id
            WHERE p.session_id=?""", (args.session,))]
    result = score({key: reference[key] for key in photos}, rows)
    result["manually_edited_rows"] = sum(bool(r["manually_edited"]) for r in rows)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
