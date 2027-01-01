"""Offline timing for classification, extraction and SQLite validation.

Run from the project root with python tests/benchmark_pipeline.py.
Set AI_IMAGES_PER_REQUEST and AI_MAX_CONCURRENCY before starting Python.
"""
from __future__ import annotations

import io
import json
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from PIL import Image


def make_page(index: int) -> tuple[str, str, bytes]:
    page = Image.new("RGB", (180, 240), "white")
    page.putpixel((index, index * 7), (index, index * 3, 10))
    out = io.BytesIO()
    page.save(out, format="JPEG", quality=92)
    return f"{index}.jpg", "image/jpeg", out.getvalue()


class SimulatedProvider:
    def __init__(self, invoice: int):
        self.invoice = str(invoice)
        self.chat = SimpleNamespace(completions=self)

    def create(self, **kwargs):
        text = kwargs["messages"][1]["content"][0]["text"]
        time.sleep(0.1)
        if "Classify" in text:
            payload = {"pages": [
                dict(photo_index=i, page_number=int(page), total_pages=12, supplier_name="Test",
                     invoice_number=self.invoice, supplier_gstin="27AAACM9401C1ZV",
                     has_medicine_rows=True, doc_type="medicine_table")
                for i, page in enumerate(re.findall(r"photo_order (\d+)", text), 1)
            ]}
        else:
            payload = {"header": {}, "items": [
                dict(item_name=f"Item {i}", source_page=int(page), row_number=i, paid_quantity=1,
                     expiry_date="12/28", batch_number=f"{page}-{i}")
                for page in re.findall(r"invoice page (\d+)", text) for i in range(1, 11)
            ]}
        choice = SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)), finish_reason="stop")
        return SimpleNamespace(choices=[choice])


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory() as root:
        os.environ.update(MEDIFLOW_DATA_DIR=root, MEDIFLOW_DB_PATH=str(Path(root) / "bench.db"))
        from backend import config, db, pipeline
        db.init_db()
        pages = [make_page(i) for i in range(12)]
        times = []
        for i in range(5):
            sid, _ = pipeline.create_session_with_photos(files=pages, created_by="benchmark")
            cfg = dict(ai_client=SimulatedProvider(i), ai_cfg={"model": "offline", "max_retries": 0})
            start = time.perf_counter()
            pipeline.classify_and_group_session(sid, **cfg)
            scan = pipeline.extract_session(sid, **cfg)
            times.append(time.perf_counter() - start)
            assert scan["status"] == "completed" and len(scan["groups"]) == 1
            assert [item["source_page"] for item in scan["groups"][0]["items"]] == [
                page for page in range(1, 13) for _ in range(10)
            ]
        print(f"12 pages, 120 rows, simulated 100 ms per call, {config.IMAGES_PER_REQUEST} image(s)/request, "
              f"{config.AI_MAX_CONCURRENCY} worker(s), median of 5 runs {statistics.median(times):.3f} s")


if __name__ == "__main__":
    main()
