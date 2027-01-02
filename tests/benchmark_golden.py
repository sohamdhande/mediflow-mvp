"""Offline regression gate for private, frozen invoice captures. Never calls an AI provider."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


def grade(expected, actual):
    """Every supplied reference cell counts. Missing groups/rows cannot inflate accuracy."""
    from backend.validation import HEADER_AMOUNTS, ROW_AMOUNTS, to_decimal
    checked, wrong, silent, structural = 0, [], [], []
    groups = list(actual["groups"])
    for index, ref in enumerate(expected):
        key = f"invoice-{index + 1}"
        matches = [g for g in groups if g["header"].get("invoice_number") == ref["header"]["invoice_number"]]
        if len(matches) != 1:
            structural.append(key + ".identity")
            continue
        group = matches[0]
        groups.remove(group)
        if group["missing_pages"] != ref.get("missing_pages", []):
            structural.append(key + ".pages")
        if len(ref["items"]) != len(group["items"]):
            structural.append(key + ".row_count")
        def compare(reference, found, amounts, path):
            nonlocal checked
            for field, target in reference.items():
                checked += 1
                value = found.get(field)
                ok = value == target
                if field in amounts and target is not None:
                    ok = to_decimal(target) is not None and to_decimal(target) == to_decimal(value)
                if not ok:
                    wrong.append(path + "." + field)
                    if not any(i.get("item_id") == found.get("id") and i.get("field") == field
                               and not i.get("acknowledged") for i in group["issues"]):
                        silent.append(wrong[-1])
        compare(ref["header"], {**group["header"], "id": None}, HEADER_AMOUNTS, key)
        for n, row in enumerate(ref["items"]):
            found = group["items"][n] if n < len(group["items"]) else {}
            compare(row, found, ROW_AMOUNTS, f"{key}.row-{n+1}")
    if groups:
        structural.append("unexpected_groups")
    return dict(checked=checked, wrong=wrong, silent=silent, structural=structural,
                accuracy=(checked-len(wrong))/checked if checked else 0,
                open_issues=sum(len(g["issues"]) for g in actual["groups"]))


def run(root, mode):
    from backend import db, pipeline
    from test_pipeline import FAKE_CFG, FakeAIClient, TEST_PASSWORD, TEST_USERS_JSON, TestClient, app
    db.init_db()
    os.environ["AUTH_USERS_JSON"] = TEST_USERS_JSON
    client = TestClient(app)
    assert client.post("/api/auth/login", json=dict(username="tester", password=TEST_PASSWORD)).status_code == 200
    raw = (root / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    fingerprint = hashlib.sha256(raw)
    # Compare modes on the same frozen inputs, including all cached model responses.
    for relative in sorted({p[m] for p in manifest["pages"] for m in ("grid", "legacy") if m in p}
                           | {p.name for p in root.glob("*.row.json")}):
        fingerprint.update(hashlib.sha256((root / relative).read_bytes()).digest())
    files, reads = [], {}
    for page in manifest["pages"]:
        image = (root / page["image"]).read_bytes()
        digest = hashlib.sha256(image).hexdigest()
        if digest != page["sha256"]:
            raise ValueError("A frozen input photo changed")
        files.append((page["image"], "image/jpeg", image))
        reads[digest] = json.loads((root / page[mode]).read_text())
    sid, _ = pipeline.create_session_with_photos(files=files, created_by="tester")
    if manifest.get("ocr"):
        ocr = (root / manifest["ocr"]).read_bytes()
        fingerprint.update(ocr)
        client.post(f"/api/sessions/{sid}/ocr-results", json=json.loads(ocr)).raise_for_status()
    from backend import row_reread
    from backend.ai_client import AIExtractionError
    def saved_crop(client, settings, raw, cols):
        path = root / (hashlib.sha256(raw).hexdigest() + ".row.json")
        if not path.is_file():
            raise AIExtractionError("No stored crop")
        return json.loads(path.read_text())
    original = pipeline._read_page
    def read(photo, client, cfg):
        return original(photo, FakeAIClient(lambda *_: reads[photo["sha256"]]), cfg)
    cfg = dict(FAKE_CFG, single_pass=True, extraction_mode=mode, row_rereads=3 if mode == "grid" else 0)
    fake = FakeAIClient(lambda *_: RuntimeError("Unexpected provider request"))
    with patch.object(pipeline, "_read_page", read), patch("backend.ai_client.make_client", side_effect=AssertionError):
        pipeline.classify_and_group_session(sid, ai_client=fake, ai_cfg=cfg, read_items=True)
        with patch.object(row_reread, "read_crop", saved_crop):
            actual = pipeline.extract_session(sid, ai_client=fake, ai_cfg=cfg)
    return dict(grade(manifest["expected"], actual), fixture=fingerprint.hexdigest(), mode=mode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=Path(os.getenv("MEDIFLOW_FIXTURES_DIR", "tests/local_fixtures")))
    parser.add_argument("--mode", choices=["legacy", "grid"], default="legacy")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--save-baseline", type=Path)
    parser.add_argument("--min-accuracy", type=float, default=1.)
    args = parser.parse_args()
    if not (args.fixtures / "manifest.json").is_file():
        parser.error("Missing private invoice captures. Supply --fixtures with a directory containing manifest.json.")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory() as temp:
        os.environ.update(MEDIFLOW_DATA_DIR=temp, MEDIFLOW_DB_PATH=str(Path(temp)/"offline.db"),
                          PYTHON_DOTENV_DISABLED="1", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="",
                          AUTH_COOKIE_SECURE="false", AI_MAX_CONCURRENCY="1")
        report = run(args.fixtures, args.mode)
    print(json.dumps(report, indent=2))
    if args.save_baseline:
        args.save_baseline.write_text(json.dumps(report, indent=2))
    if args.baseline:
        old = json.loads(args.baseline.read_text())
        if old["fixture"] != report["fixture"] or set(report["wrong"]) - set(old["wrong"]):
            return 1
    return int(bool(report["structural"] or report["silent"] or report["accuracy"] < args.min_accuracy))


if __name__ == "__main__":
    raise SystemExit(main())
