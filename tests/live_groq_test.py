"""Manual live Groq integration test (uses GROQ_API_KEY from .env).

Usage:
    python tests/live_groq_test.py path/to/page1.jpg [path/to/page2.jpg ...]
"""
from __future__ import annotations

import json
import mimetypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import config, db, pipeline


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python tests/live_groq_test.py <image1> [image2 ...]")
    cfg = config.get_ai_settings()
    if not config.has_real_api_key(cfg.get("api_key")):
        raise SystemExit(str(cfg["missing_message"]))

    db.init_db()
    files = []
    for arg in sys.argv[1:]:
        path = Path(arg)
        if not path.is_file():
            raise SystemExit(f"File not found: {path}")
        ctype = mimetypes.guess_type(path.name)[0] or "image/jpeg"
        files.append((path.name, ctype, path.read_bytes()))

    session_id, _ = pipeline.create_session_with_photos(files=files, created_by="live_test", title="Live Groq test")
    print(f"Created session {session_id} with {len(files)} page(s). Running Stage 2/3 classification & grouping...")
    pipeline.classify_and_group_session(session_id)
    print("Running Stage 4 medicine extraction...")
    session = pipeline.extract_session(session_id)
    print(json.dumps(
        {
            "session_id": session["id"],
            "status": session["status"],
            "groups": [
                {
                    "id": g["id"],
                    "label": g["label"],
                    "status": g["status"],
                    "header": g["header"],
                    "pages": len(g["pages"]),
                    "items": len(g["items"]),
                    "missing_pages": g["missing_pages"],
                    "issues": [i["message"] for i in g["issues"]],
                }
                for g in session["groups"]
            ],
        },
        indent=2,
        ensure_ascii=False,
    ))


if __name__ == "__main__":
    main()

