-- MediFlow v0.3 — Critical Field Evidence, Raw/Normalized Identifiers & OCR Cache
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS critical_field_evidence (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES invoice_groups(id) ON DELETE CASCADE,
    item_id TEXT REFERENCES medicine_items(id) ON DELETE CASCADE,
    field_name TEXT NOT NULL,
    raw_value TEXT,
    normalized_value TEXT,
    ocr_value TEXT,
    vision_value TEXT,
    corrected_value TEXT,
    corrected_by TEXT,
    corrected_at TEXT,
    confidence REAL,
    status TEXT NOT NULL DEFAULT 'not_detected', -- verified, review, error, not_detected
    ambiguity_reason TEXT,
    source_page INTEGER,
    source_photo_id TEXT REFERENCES uploaded_photos(id) ON DELETE SET NULL,
    source_bbox_json TEXT, -- [x1, y1, x2, y2] in original/processed image coordinates
    crop_path TEXT,
    confirmed INTEGER NOT NULL DEFAULT 0,
    confirmed_by TEXT,
    confirmed_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cfe_group ON critical_field_evidence(group_id);
CREATE INDEX IF NOT EXISTS idx_cfe_field ON critical_field_evidence(group_id, field_name);

CREATE TABLE IF NOT EXISTS ocr_cache (
    photo_id TEXT NOT NULL REFERENCES uploaded_photos(id) ON DELETE CASCADE,
    engine TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (photo_id, engine)
);
