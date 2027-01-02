CREATE TABLE IF NOT EXISTS invoice_layouts (
    gstin TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    titles TEXT NOT NULL,
    mapping TEXT NOT NULL,
    confirmed_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (gstin, fingerprint)
);
