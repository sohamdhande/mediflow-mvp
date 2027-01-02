CREATE TABLE IF NOT EXISTS row_checks (
    group_id TEXT NOT NULL REFERENCES invoice_groups(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    PRIMARY KEY (group_id, item_id)
);
