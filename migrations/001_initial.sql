-- MediFlow Purchase Scanner — SQLite Schema (Migration 001)
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_sessions (
    id TEXT PRIMARY KEY,
    created_by TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'uploaded', -- uploaded, processing, partial, completed, cancelled, failed
    title TEXT,
    idempotency_key TEXT UNIQUE,
    photo_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS uploaded_photos (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES scan_sessions(id) ON DELETE CASCADE,
    original_filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    width INTEGER,
    height INTEGER,
    original_path TEXT NOT NULL,
    enhanced_path TEXT NOT NULL,
    upload_order INTEGER NOT NULL,
    is_duplicate_of TEXT REFERENCES uploaded_photos(id) ON DELETE SET NULL,
    doc_type TEXT NOT NULL DEFAULT 'unknown', -- invoice_header, medicine_table, continuation, totals, terms, signature_footer, delivery_doc, unrelated, unknown
    classification_confidence REAL,
    identity_json TEXT, -- Stage 3 extracted identity JSON
    preprocess_notes_json TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_photos_session ON uploaded_photos(session_id);
CREATE INDEX IF NOT EXISTS idx_photos_sha256 ON uploaded_photos(sha256);

CREATE TABLE IF NOT EXISTS suppliers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    gstin TEXT UNIQUE,
    layout_notes TEXT,
    default_date_format TEXT,
    scheme_rules_json TEXT,
    validation_rules_json TEXT,
    default_template_id TEXT,
    product_code_map_json TEXT, -- {normalized_name: internal_code}
    corrections_json TEXT,      -- historical operator correction hints
    approved_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS csv_templates (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    supplier_id TEXT REFERENCES suppliers(id) ON DELETE SET NULL,
    source_filename TEXT,
    headers_json TEXT NOT NULL,
    sample_row_json TEXT,
    mapping_json TEXT NOT NULL,
    date_format TEXT,
    encoding TEXT NOT NULL DEFAULT 'utf-8-sig',
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invoice_groups (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES scan_sessions(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', -- pending, processing, review, verified, error, approved, exported
    grouping_confidence REAL,
    grouping_reason TEXT,
    supplier_id TEXT REFERENCES suppliers(id) ON DELETE SET NULL,
    template_id TEXT REFERENCES csv_templates(id) ON DELETE SET NULL,
    is_non_invoice INTEGER NOT NULL DEFAULT 0,
    expected_total_pages INTEGER,
    missing_pages_json TEXT,
    duplicate_invoice_warning TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_groups_session ON invoice_groups(session_id);

CREATE TABLE IF NOT EXISTS invoice_headers (
    group_id TEXT PRIMARY KEY REFERENCES invoice_groups(id) ON DELETE CASCADE,
    supplier_name TEXT,
    supplier_gstin TEXT,
    invoice_number TEXT,
    invoice_date TEXT,
    due_date TEXT,
    buyer_name TEXT,
    buyer_gstin TEXT,
    buyer_code TEXT,
    place_of_supply TEXT,
    order_number TEXT,
    irn TEXT,
    taxable_total TEXT,
    cgst_total TEXT,
    sgst_total TEXT,
    igst_total TEXT,
    round_off TEXT,
    invoice_total TEXT,
    confidence_json TEXT,
    source_pages_json TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invoice_pages (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES invoice_groups(id) ON DELETE CASCADE,
    photo_id TEXT NOT NULL REFERENCES uploaded_photos(id) ON DELETE CASCADE,
    page_order INTEGER NOT NULL,
    printed_page_number INTEGER,
    printed_total_pages INTEGER,
    role TEXT NOT NULL DEFAULT 'invoice_page', -- invoice_page, attachment, non_invoice
    UNIQUE(group_id, photo_id)
);

CREATE INDEX IF NOT EXISTS idx_invpages_group ON invoice_pages(group_id);

CREATE TABLE IF NOT EXISTS extraction_batches (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES invoice_groups(id) ON DELETE CASCADE,
    batch_index INTEGER NOT NULL,
    photo_ids_json TEXT NOT NULL,
    page_numbers_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', -- pending, running, succeeded, failed, cancelled
    attempt_count INTEGER NOT NULL DEFAULT 0,
    provider TEXT,
    model TEXT,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    raw_response_json TEXT,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE(group_id, batch_index)
);

CREATE INDEX IF NOT EXISTS idx_batches_group ON extraction_batches(group_id);

CREATE TABLE IF NOT EXISTS medicine_items (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES invoice_groups(id) ON DELETE CASCADE,
    batch_id TEXT REFERENCES extraction_batches(id) ON DELETE SET NULL,
    source_photo_id TEXT REFERENCES uploaded_photos(id) ON DELETE SET NULL,
    source_page INTEGER,
    row_number INTEGER,
    item_order INTEGER NOT NULL DEFAULT 0,
    material_code TEXT,
    item_name TEXT,
    hsn_code TEXT,
    pack TEXT,
    manufacturer_name TEXT,
    batch_number TEXT,
    manufacturing_date TEXT,
    expiry_date TEXT,
    invoice_quantity TEXT,
    paid_quantity TEXT,
    bonus_quantity TEXT,
    purchase_rate TEXT,
    billing_rate TEXT,
    ptr TEXT,
    pts TEXT,
    mrp TEXT,
    discount_percent TEXT,
    discount_amount TEXT,
    taxable_value TEXT,
    cgst_rate TEXT,
    cgst_amount TEXT,
    sgst_rate TEXT,
    sgst_amount TEXT,
    igst_rate TEXT,
    igst_amount TEXT,
    net_amount TEXT,
    confidence_json TEXT,
    row_warnings_json TEXT,
    row_status TEXT NOT NULL DEFAULT 'review', -- verified, review, error
    is_duplicate_flag INTEGER NOT NULL DEFAULT 0,
    duplicate_of_item_id TEXT REFERENCES medicine_items(id) ON DELETE SET NULL,
    manually_edited INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_items_group ON medicine_items(group_id);

CREATE TABLE IF NOT EXISTS validation_issues (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES invoice_groups(id) ON DELETE CASCADE,
    item_id TEXT REFERENCES medicine_items(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    severity TEXT NOT NULL, -- error, review, info
    category TEXT NOT NULL, -- invoice, medicine, financial, quantity, completeness, duplicate
    field TEXT,
    message TEXT NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    acknowledged_by TEXT,
    acknowledged_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_issues_group ON validation_issues(group_id);

CREATE TABLE IF NOT EXISTS approval_records (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES invoice_groups(id) ON DELETE CASCADE,
    approved_by TEXT NOT NULL,
    status TEXT NOT NULL, -- approved, rejected, reopened
    notes TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS generated_exports (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES invoice_groups(id) ON DELETE CASCADE,
    template_id TEXT REFERENCES csv_templates(id) ON DELETE SET NULL,
    filename TEXT NOT NULL,
    file_path TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    generated_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_exports_group ON generated_exports(group_id);

