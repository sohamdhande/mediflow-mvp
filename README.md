# MediFlow Purchase Scanner

A page-aware, multi-invoice pharmaceutical purchase scanner built for wholesale medical agencies (1–5 users).
It separates multiple suppliers automatically, persists every invoice and photograph in SQLite, validates financial math with Python `Decimal`, requires operator approval before export, and outputs exact CSV/Excel-derived MediVision templates.

## Architecture Overview

| Module | Responsibility |
| --- | --- |
| `backend/config.py` | Centralized environment settings (Gemini, Groq, Z.ai, NVIDIA or OpenAI provider, model, batch limits, timeouts, paths). |
| `backend/db.py` & `migrations/001_initial.sql` | SQLite (WAL mode, foreign keys) persistence for sessions, photos, invoice groups, headers, pages, extraction batches, medicine items, suppliers, templates, validation issues, approvals, and exports. |
| `backend/schemas.py` | Strict Pydantic v2 schemas for Stage 2/3 identity, Stage 4 medicine rows, and all REST requests. |
| `backend/preprocess.py` | Stage 1: EXIF correction, local OCR orientation, RGBA→white compositing, SHA-256 duplicate detection, autocontrast/sharpness enhancement, preserving both original and enhanced files. |
| `backend/prompts.py` | Independent page classification/identity prompt and conservative multi-line medicine extraction prompt. |
| `backend/ai_client.py` | Cloud API client with exponential backoff, rate-limit handling, JSON fence stripping, and single-pass JSON syntax repair. |
| `backend/grouping.py` | Deterministic invoice identity grouping engine (never merges conflicting GSTINs/invoice numbers, flags missing identities, attaches continuation pages only with evidence). |
| `backend/dedup.py` | Deterministic duplicate row flagging (never deduplicates only by medicine name; never silently deletes rows). |
| `backend/validation.py` | Python `Decimal` validation engine (identity, completeness, missing pages, quantities, GST sums, header total reconciliation, duplicate invoice history check). |
| `backend/csv_engine.py` | Multi-template `.csv` and `.xlsx` parser, supplier product-code lookup, leading-zero/decimal formatting, preview, and archived export generation. |
| `backend/pipeline.py` | Orchestrates session creation, Stage 2/3 grouping, batch-level replacement retries, manual split/move/merge/reorder, and validation refresh. |
| `backend/auth.py` | Salted `scrypt` password hashing, `HttpOnly` expiring server-side sessions, brute-force rate limiting, CSRF same-origin verification, and security headers. |

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Node 22 or newer builds the authenticated browser OCR assets.
npm ci
npm run build:ocr
cp .env.example .env
# Add GROQ_API_KEY and AUTH_USERS_JSON (generate user hashes with: python -m backend.hash_password)
uvicorn backend.app:app --reload --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` and sign in.

## Device OCR setup and recovery

Open the scanner on localhost or HTTPS in a browser with WebAssembly, Web Workers and OffscreenCanvas. Download the two English PaddleOCR models once per browser profile. The app checks sizes and digests before saving both models together. The first startup also loads the worker and ONNX runtime. Wait for **OCR ready** after the recognition test.

- If models are already installed, select **Retry initialization**. Use **Verify models** to check storage. Reinstall only if verification fails or the model version changed.
- An initialization timeout closes the worker and leaves saved models intact. **Skip device OCR for this scan** bypasses local startup. Server OCR requires an available adapter, usually Tesseract. Check the page counts and engine names on each invoice.
- Photos still upload to the server for AI processing. Device OCR provides a second reading of the invoice. It does not make the application offline.
- If processing is interrupted after upload, open **Scan history** to reconnect. Resume grouping or retry pending batches from that scan. **Group only** defers item extraction.

## Access, approval and exports

Operators can see and edit their own scans. Administrators can access all scans and download a database backup. Suppliers and templates remain shared. Unsaved header drafts are held in the current tab. Save them before closing the tab.

Resolve a header disagreement in the evidence panel after checking the source image. Choose the displayed value, keep the current header, or type the printed value. Review the preview again after edits. Moving pages invalidates earlier confirmations and refreshes evidence where applicable.

| Format | Intended use |
| --- | --- |
| CSV for spreadsheets | Prefixes formula-like text with an apostrophe. Spreadsheet applications may infer types. |
| Excel workbook | Stores headers and values as text, including leading zeros and literal formula-like strings. |
| Exact MediVision CSV | Direct import. This preserves formula-like strings, so avoid opening this file in a spreadsheet. |

The preview includes every mapped row. All three formats are archived on the invoice. Deleting the session removes its invoices, stored photos, evidence and archives.

## Scan accuracy and review

- Install Tesseract with English data for local orientation checks (macOS `brew install tesseract`, included in Docker). The scanner compares reading directions for large images when upright text is unclear. This adds local processing time. Only the enhanced copy rotates. If Tesseract is unavailable or inconclusive, inspect the page direction in the viewer. Start a new scan to reprocess old photos.
- For best results photograph one whole sheet at a time. Keep the table straight, fill the frame and include all page edges. Use the full-size source links to check small print.
- The single-pass model reports a visible row count separately from its rows. The app compares that count with saved items and flags discontinuous serials within pages. These checks cannot catch every omission. Check both pages if a row crosses a page break.
- Totals, rate calculations, suspicious batch dates and ambiguous quantities require review. Line and explicit round-off differences over ₹0.02 are flagged. Without a printed round-off, invoice reconciliation allows ₹0.50. Some layouts print pre-tax net values or additional deductions. Verify against the source and confirm only when the values are correct.
- Approval requires resolving each open issue. Invalid numbers and blank paid or printed quantity fields used by the selected template must be fixed or remapped before approval. The app never assumes a printed quantity is paid. Confirm the preview before exporting.

## Cloud provider selection

Set one `AI_PROVIDER` in the server's `.env`, add its corresponding key, and restart the server. The scanner shows the configured model. Provider selection is explicit. A quota error never forwards an invoice to another service.

| AI_PROVIDER | Model | Credential | Use |
| --- | --- | --- | --- |
| `gemini` | `gemini-2.5-flash` by default | `GEMINI_API_KEY` | Optional escalation with `GEMINI_AUTO_ESCALATE=true` |
| `groq` | `qwen/qwen3.8-27b` by default | `GROQ_API_KEY` | Existing default |
| `zai` | `glm-4.6v-flash` | `ZAI_API_KEY` | [Standard API key](https://z.ai/manage-apikey/apikey-list) and [account limits](https://z.ai/manage-apikey/rate-limits). Confirm [pricing](https://docs.z.ai/guides/overview/pricing) before use. |
| `nvidia` | `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` | `NVIDIA_API_KEY` | [NVIDIA hosted trial](https://build.nvidia.com/) for internal evaluation using synthetic, non-confidential data only |
| `openai` | `gpt-4o` by default | `OPENAI_API_KEY` | Existing optional provider. Usage charges may apply. |

Check the selected service's terms and data controls before uploading business records. Z.ai's [API terms](https://docs.z.ai/legal-agreement/terms-of-use) prohibit HIPAA-regulated data. The [NVIDIA trial terms](https://assets.ngc.nvidia.com/products/api-catalog/legal/NVIDIA%20API%20Trial%20Terms%20of%20Service.pdf) restrict production use and confidential, financial, and personal information.

Automatic scans use one request per unique photo by default on Gemini, Z.ai and NVIDIA, and on Groq when `AI_IMAGES_PER_REQUEST=1`. The server groups pages and assigns row sources after receiving the results. Retries and JSON repair may add calls. Classification-only uploads and the legacy route retain their separate flows. Set `AI_SINGLE_PASS=false` to use separate classification and extraction, particularly if the combined output exceeds the provider budget. Z.ai and NVIDIA have separate output settings, `ZAI_MAX_COMPLETION_TOKENS` and `NVIDIA_MAX_COMPLETION_TOKENS`, both defaulting to 8192.

## AI throughput and recovery

MediFlow runs up to `AI_MAX_CONCURRENCY=2` requests at once across all users in one server process. The limit is clamped to 1–6. Independent requests can finish in any order. Headers and medicine rows are merged in page order. The automatic scan reuses one HTTP client across classification and extraction.

- `AI_IMAGES_PER_REQUEST` sets the number of images in each provider call (1–3). Start with one for dense tables or small completion budgets. Larger batches reduce round trips if the full JSON fits.
- Set `AI_MAX_CONCURRENCY=1` if your account hits frequent rate limits. Raising concurrency cannot raise a provider quota. Restart the server after changing these settings.
- Truncated output is flagged. Check the token allowance before retrying. A smaller image batch setting applies to newly created batches.
- Open a failed scan in history to retry grouping. Previously classified photos in that scan are reused. Once groups exist, start a fresh scan to reclassify. This protects saved edits and approvals.
- Extraction retries only pending and failed batches. Cancelling discards late results. A provider may still charge for requests already sent. A server restart marks interrupted work for retry.
- After editing an invoice or changing its export mapping, approve it again before downloading the CSV.

## Adding or Rotating Users

```bash
python -m backend.hash_password
```

Merge the printed JSON entry into `AUTH_USERS_JSON` in `.env` and restart the server. Plaintext passwords are never stored.

## Running Automated Tests

```bash
python -m pip install pytest
# Rebuilds the worker, then runs the OCR and UI tests.
npm run test:ocr
python -m pytest -q
```

Run the offline benchmark with `python tests/benchmark_pipeline.py`. It uses a temporary database, synthetic pages, and 100 ms of simulated latency per call. It times classification through validation, excluding upload and preprocessing.

The manual two-stage integration test sends the supplied photos to the configured cloud provider. Use synthetic samples and check the selected provider first.

```bash
python tests/live_groq_test.py path/to/page1.jpg path/to/page2.jpg
```

## Deployment & Backup Notes

- For local Docker Compose use `docker compose --env-file /dev/null up --build` on macOS or Linux. Create `.env` first. The app reads it from a read-only mount. This avoids Compose substitution inside password hashes. The default data bind mount maps `./data` to `/app/data`. Keep the container data path unchanged.
- The default `render.yaml` is for temporary demos. Use synthetic data. The optional `render.persistent.yaml` describes a paid service with a 5 GB disk at `/app/data`. Check capacity, cost and [Render disk settings](https://render.com/docs/disks) before deploying. A new disk does not copy existing files. Back up existing scans first.
- Run behind HTTPS with `AUTH_COOKIE_SECURE=true`.
- Persist the `./data` directory (`mediflow.db`, `photos/`, `exports/`) on a durable volume.
- **Scan history → Backup database** (`GET /api/backup/db`) downloads a consistent SQLite snapshot. Back up photos and exports separately.
- Before upgrading, stop writes and back up the database, photos and exports together. Startup checks historical header and evidence disagreements and may return affected approvals to review. Archived exports are preserved.
- To restore, stop the service, preserve the current data directory and restore the database snapshot and matching photos and exports into a clean directory at the same absolute paths. Do not mix an old snapshot with newer SQLite WAL files. Start one worker and check the restored scans, cropped evidence and archived downloads before accepting new uploads.
- Use a single server worker. Login sessions, provider concurrency limits, and startup recovery assume one process.

## Important Limitations

- Pipeline tests use simulated provider responses. Orientation checks and validation replays do not measure model accuracy. Evaluate each provider with the same independently reviewed, authorized samples and include failed scans in the results.
- Perspective/quadrilateral document cropping is intentionally skipped in Stage 1 so table columns are never accidentally clipped.

### Score a saved scan offline

Run `python tests/score_scan.py SESSION_ID data/scan-reference.json` from the project root. The command reads the local database in read-only mode. Keep the reference private in the ignored data directory. Use a JSON object keyed by each original photo's SHA-256 hash, then its printed row numbers, then the fields to compare.

```json
{
  "replace-with-original-sha256": {
    "1": {"invoice_quantity": "12", "expiry_date": "JUN-28", "batch_number": "001A"}
  }
}
```

Only the listed fields are scored. Compare unedited sessions using identical photos and check the reference against the source first. This measures saved row transcription, including any operator edits, and requires printed serials. Missing or ambiguous serials count as misses for every listed field. Unexpected rows are reported separately. Numeric fields compare as decimals and text compares without case or outer whitespace. A different date format counts as a mismatch.

## Printed columns preview

Select **Read by printed columns** before scanning all pages together. The server can default new automatic scans to this mode with `EXTRACTION_MODE=grid`. The default is `legacy`. Group-only scans and manual batch extraction use the existing workflow. Restart the server after changing configuration. Startup creates the layout and row audit tables. Use durable storage for the database and photos.

The reader preserves column order, repeated headings and empty cells. **Match columns** opens unresolved columns. Check the sample row and apply a mapping before editing individual rows. Optionally remember it for the same supplier GSTIN and ordered, normalized headings. A different heading sequence gets a fresh mapping. Applying a layout uses the saved transcription and does not call the model. The mapping does not fix a misread cell or a missing line.

A readable e-invoice QR provides a comparison only. Its signature is unchecked. Review unresolved differences against the original. For disputed rows with a matched OCR crop, the server can send up to three additional row images per invoice to the configured AI service. Set `GRID_ROW_REREADS=0` to disable these requests. Automatic corrections are restricted to corroborated first-word spelling edits and unit PTR or MRP, require a matching batch and must reduce open checks. Review the correction history before approval. Explicitly confirmed partial exports have a `PARTIAL_` filename prefix.

### Offline regression check

Run from the repository root with Python dependencies installed and OCR assets built. The private directory is excluded from Git and Docker. Keep it out of shared archives. The runner creates a temporary database and replays frozen responses without an AI key.

```sh
npm run test:ocr
python -m pytest -q tests/test_*.py
python tests/benchmark_golden.py --mode legacy --save-baseline tests/local_fixtures/baseline.json
python tests/benchmark_golden.py --mode grid --baseline tests/local_fixtures/baseline.json
```

Each command can be run independently. The baseline command writes the result even when the strict check fails. The default gate fails on any wrong reference cell, missing or extra groups or rows, incorrect missing-page lists, or an error with no matching field warning. Comparing against a baseline also rejects changed fixtures and new incorrect cells. Only fields included in the reference are scored.

For a new private set, pass `--fixtures DIRECTORY`. Its `manifest.json` contains a `pages` array with relative file names for `image`, `legacy` and `grid` plus the image's `sha256`, an optional `ocr` file containing the device submission, and an `expected` array of hand-checked invoices. Each reference has a `header` including `invoice_number`, ordered `items`, and optional `missing_pages`. Store each model response as its parsed JSON object. A saved focused read is a pair of row object and token count in `<crop SHA-256>.row.json`. Missing reads leave the dispute open. Repeat on unseen layouts and compare actual exported columns before promoting the preview.
