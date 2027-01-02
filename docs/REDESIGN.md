# MediFlow Redesign Plan

**Status:** Approved with 9 modifications (2027-01-02) · Implementing Phase 0 only  
**Baseline commit:** `92376be` (`main`, local, unpushed)  
**North star:** A clean pharmaceutical purchase bill takes **2 clicks** — add photos, download CSV. Everything else happens automatically. A doubtful bill never guesses — it shows only the doubtful field right beside its upright photo crop.

### Approved Decisions (Lock-In)

1. **On-device PaddleOCR:** Remove it **only once** the replacement (server Tesseract + QR + blind crop second-reads) performs **at least as well** on the `tests/local_fixtures` scorecard.
2. **Auto-approval starts in shadow mode:** Mark eligible bills as `would_auto_approve = true` with evidence, **but still require operator approval**. The owner decides when to flip auto-approval live based on real-bill scorecard results.
3. **Blind second reads:** Every second-read / verification call must be **blind** — never show it the first answer, candidate value, or hint.
4. **Quantity promotion rule:** Copy `invoice_quantity` into `paid_quantity` **only if** there is clearly no free/bonus/scheme column or wording **AND** both line math and invoice quantity totals agree.
5. **Admin-only shared config:** Only `admin` can create, edit, or delete **suppliers**, **CSV templates**, **saved column layouts**, and the **item master**. Operators can read/use them to scan, review, and export their own bills.
6. **Hosting & sync vault:** Keep current hosting for now (Render Free / current setup). **Still secure the sync vault** (role checks, no approval forgery, timestamp parsing, logout cleanup, size warnings).
7. **Default download format:** Default **Download CSV** to **Exact MediVision CSV** (`import`) when the selected template is the MediVision template.
8. **Phone capture:** Support **both** gallery multi-select and camera capture on phones.
9. **No deletions of existing data/files yet:** Keep existing DB rows, orphaned photos, `.pytest_cache/*.webp`, and stray files untouched until explicitly approved.

---

## 0. Current Baseline & Pending Checks (Read-Only Evidence)

Before redesigning anything, here is what the current local database (`data/mediflow.db`, 37 invoice groups total; 22 `error`, 8 `review`) actually hits in practice. No invoice contents, names, or GSTINs are included.

| Pending Check | Count (in `error`/`review`) | What the Data Shows | Root Cause | Planned Fix |
| --- | --- | --- | --- | --- |
| **`MISSING_PAGES`** | 18 groups (17 open; 22 across all groups) | `(expected=2, attached=1)`: 14 groups · `(expected=3, attached=1)`: 7 groups · `(expected=2, attached=2)`: 1 group. Session photo counts: 9 from 1-photo sessions, 13 from 2-photo sessions. | Mostly partial uploads (only 1 page of a 2–3 page bill uploaded) or a page 2 getting split into a separate group when invoice number is missing/misread. In 1 case both pages attached but printed page numbers collided. Also older DB rows stored severity `error`; current `validation.py` emits `review`. | Add a prominent **“Add missing page N”** drop/camera button right on the bill card (rescanning merges/reuses existing pages instead of starting over), tighten continuation-page matching, and let operators explicitly export as `PARTIAL_` in one click when only part of a bill is needed. |
| **Tax mismatches** (`ITEM_TAX_SUM_MISMATCH`, `TAX_RATE_MISMATCH`, `TAXABLE_TOTAL_MISMATCH`, `INVOICE_TOTAL_MISMATCH`) | `ITEM_TAX_SUM_MISMATCH`: 43 open / 12 groups (50 all rows) · `TAX_RATE_MISMATCH`: 24 / 3 groups · `TAXABLE_TOTAL_MISMATCH`: 8 / 8 groups · `INVOICE_TOTAL_MISMATCH`: 8 / 8 groups | In `ITEM_TAX_SUM_MISMATCH` (50 rows): **48/50** have `discount_amount` populated, and **34/50** have **both `CGST` and `IGST` populated** (0/50 lack line tax amounts). 20/50 also have `net_amount == taxable_value`. | Two bugs combine: (1) Vision shifts blank `IGST` columns or duplicates tax values into both `CGST` and `IGST` (impossible on a single Indian intra-state GST line), and (2) some bills print gross vs. post-discount values in adjacent columns so `taxable + GST ≠ net_amount`. Also stale DB rows predate newer validation rules. | Enforce mutual exclusion (`CGST/SGST` **or** `IGST`, never both) as a structured schema/validation check; trigger a focused crop re-read on disputed tax columns; compute tax base unambiguously from `qty × rate − discount` verified against printed footer totals. |
| **`EMPTY_EXPORT_QUANTITY`** | 32 open / 8 groups | **25/32 (78%)** have `paid_quantity` blank while `invoice_quantity` **is populated**. **7/32** have both blank. **0/32** have `paid_quantity` filled and `invoice_quantity` blank. | The default MediVision template maps `Qty → item.paid_quantity`. When a bill has a single quantity column or ambiguous scheme wording, extraction fills `invoice_quantity` and leaves `paid_quantity` null. | Copy `invoice_quantity` into `paid_quantity` (with provenance flag) **only if** there is clearly no free/bonus/scheme column or wording **AND** both line math and quantity totals agree. Otherwise never guess — surface just the Qty cell beside its crop with 1-tap `Paid` / `Free` inputs. |
| **`BATCH_FAILED`** | 9 open / 9 groups | **5/9 (56%)** `rate_limit` (429/quota) · **2/9 (22%)** AI schema `validation` failure after retries · **1/9 (11%)** `output_truncated` (`finish_reason=length`) · **1/9 (11%)** `provider_4xx`. All 9 have `provider=NULL, model=NULL` in `extraction_batches`. | `ai_client.py` sleeps inside the global 2-thread `_workers` pool during 429 backoff (starving other pages/users), `_commit_batches` does not record `provider`/`model` on failure, and dense pages can hit completion limits or emit invalid JSON. | Move retry scheduling out of the worker pool (non-blocking delayed retry / token-bucket limiter), always persist `provider`, `model`, `finish_reason`, and HTTP status on failed batches, auto-retry truncated/invalid JSON once with higher token cap or single-page fallback, and auto-resume transient failures instead of dumping users into manual retry pills. |
| **`OCR_ROW_CONFLICT`** *(bonus signal)* | 52 total (44 open) / 6 groups | **49/68 (72%)** of all `OCR_ROW_CONFLICT` rows across the DB are **`item_name` only**. Financial/ID fields are rare (`net_amount`: 6, `hsn_code`: 3, `expiry_date`: 3, `batch_number`: 3, `ptr`: 2, `mrp`: 1, `invoice_quantity`: 1). 15/16 `ocr_runs` used `paddleocr-js`. | On-device PaddleOCR fragments wrapped medicine names and merges neighboring pack/HSN tokens, creating noisy conflicts that block approval on perfectly readable bills. | Replace noisy whole-page `item_name` OCR diffing with **item master matching** + **targeted server/crop corroboration** strictly for critical fields (batch, expiry, qty, prices, invoice #, GSTIN). |

---

## 1. New Flow & Screens (Desktop and Phone)

### The 2-Click Clean-Bill Flow

Today a clean bill takes **~8–12 clicks + native popups** (select photos → Scan → wait for slow browser OCR + AI → open group → clear noisy `OCR_ROW_CONFLICT`/`MISSING_PTR` warnings → Approve → pick format → Download → confirm popup).

In the redesigned app:

```mermaid
flowchart LR
    A["1. Add photos\n(drop / select / camera Done)"] --> B["Auto-upload & background pipeline\n(orient, QR, AI read, group,\nmaster match, validate, auto-approve)"]
    B -->|"All checks pass\n(Clean bill)"| C["2. Download CSV\n(remembered default format)"]
    B -->|"1+ doubtful field\n(Needs you)"| D["Quick-fix queue:\nONLY doubtful field + crop"]
    D -->|"All resolved → auto-approved"| C
```

- **Click 1:** Add photos (desktop: drop files/folder or pick files; phone: **both** gallery multi-select **and** camera capture are supported). Upload and processing **start immediately** — no separate “Scan invoices” button.
- **Background work (0 clicks):** Orient pages, decode e-invoice QR, read each photo independently with Vision AI, group by invoice, match medicines against the item master, apply remembered supplier template/column layout, run all math/GST/ID/blind-evidence checks, and record **shadow auto-approval** (`would_auto_approve = true` while still requiring approval until enabled by the owner).
- **Click 2 (once auto-approval is switched on):** Click **Download CSV** on the ready bill card (defaults to **Exact MediVision CSV** for the MediVision template; spreadsheet-safe CSV and Excel stay in the split dropdown — no confirm popup). During shadow mode, bills that *would* auto-approve show a `Would auto-approve ✓` badge and one-click **Approve** before downloading.

> Multi-photo sessions with multiple suppliers automatically create one card per invoice bill on the same screen. “Download all ready CSVs” exports all auto-approved bills in one click (zip or sequential download).

### Screen Architecture (3 Screens Total, Down from 4 + 5 Modals + 10 Popups)

1. **Inbox / Bills (Home)** — replaces both “New scan” and “Scan history”.
   - Top dropzone bar (Desktop) / floating **Scan** button (Phone).
   - Live status queue with three simple groups: **Ready to download**, **Needs your check (N)**, **Processing / Failed**.
   - Ready bills show: Supplier, Invoice #, Date, Item count, Total, `Auto-approved ✓`, and primary **Download CSV** button. (One secondary chevron opens format choice, preview, or full bill view.)
   - Flagged bills show: Supplier, Invoice #, `3 checks`, and primary **Fix 3 checks →** button.
   - Search & filter bar (supplier, invoice #, date, status) replaces paginated history dump.
2. **Focus Review (Flagged Bills Only)** — replaces the cluttered Review screen (`batchStrip`, `invoiceLayouts`, `warningsCard`, `photoViewer`, `headerPanel`, `evidenceCard`, `itemRows`, `exportBar`).
   - Shows **one card per doubtful item/field**, sorted by severity (Critical first: missing pages, batch, expiry, qty, prices, GSTIN/invoice #).
   - Each card displays:
     - **High-res upright photo crop** of the exact printed row or header field (tap/click to peek at full page).
     - **Field label + competing readings** (e.g., `Vision: 12`, `QR/2nd read: 10`, `Expected from math: 10`).
     - **One-tap actions** (e.g., `Use 10`, `Use 12`, or inline text input + Enter to accept and advance to next check).
   - Once the last check is resolved, the bill **auto-approves** and turns into a **Download CSV** button (no separate Approve click).
   - An expandable **“View full bill & edit all rows”** drawer stays available when the operator wants to add/delete a row, split/merge/move pages, or inspect the full table.
3. **Settings (Admin-focused)** — consolidates Suppliers, Templates, Item Master, Saved Layouts, and Backups into tabs.
   - **Item Master:** upload CSV/XLSX, see item count, last updated, and fuzzy-match rules.
   - **Suppliers & Layouts:** auto-created on first resolved bill; inline editing, alias history, delete.
   - **Export Templates:** upload CSV/XLSX, column mapping, default format (CSV / XLSX / Exact MediVision CSV), date/decimal rules.
   - **System / Backups (Admin only):** DB backup (excluding auth tokens), retention schedule, AI provider/quota status, user list.

### Desktop vs. Phone Layout

```text
DESKTOP (≥ 1024px)
┌───────────────────────────────────────────────────────────────────────┐
│ MediFlow   [Search bills…]                [Settings] [AI ●] [Account] │
├───────────────────────────────────────────────────────────────────────┤
│  ┌─────────────────────────────────────────────────────────────────┐  │
│  │  ＋ Drop bill photos or folder here (processing starts auto)    │  │
│  └─────────────────────────────────────────────────────────────────┘  │
│                                                                       │
│  READY TO DOWNLOAD (2)                      [Download all ready CSV]  │
│  ┌─────────────────────────────────────────────────────────────────┐  │
│  │ Supplier A · INV-001 · 12 items · ₹14,220   Auto-approved ✓     │  │
│  │                                          [Download CSV ▾] [⋯]   │  │
│  └─────────────────────────────────────────────────────────────────┘  │
│                                                                       │
│  NEEDS YOUR CHECK (1)                                                 │
│  ┌─────────────────────────────────────────────────────────────────┐  │
│  │ Supplier B · INV-002 · 3 checks · Batch, Qty, Tax               │  │
│  │                                               [Fix 3 checks →]  │  │
│  └─────────────────────────────────────────────────────────────────┘  │
└───────────────────────────────────────────────────────────────────────┘

Focus Review (split pane):
┌───────────────────────────┬───────────────────────────────────────────┐
│ Field 1 of 3 · Qty        │  [   High-res upright crop of row   ]     │
│ Med Alpha · Batch B101    │  (Click to open full page)                │
│ AI read:  12              ├───────────────────────────────────────────┤
│ Math says: 10 (10×₹50=₹500)│ [Use 10]  [Use 12]  [Type value…][Save]  │
│                           │  ← Prev      [Full bill]      Skip/Next → │
└───────────────────────────┴───────────────────────────────────────────┘
```

```text
PHONE (< 768px)
┌──────────────────────────────┐
│ MediFlow          [⚙] [AI ●] │
├──────────────────────────────┤
│ NEEDS YOU (1)                │
│ ┌──────────────────────────┐ │
│ │ Supplier B · INV-002     │ │
│ │ 3 checks · Batch, Qty    │ │
│ │ [ Fix 3 checks → ]       │ │
│ └──────────────────────────┘ │
│                              │
│ READY (2)                    │
│ ┌──────────────────────────┐ │
│ │ Supplier A · INV-001     │ │
│ │ 12 items · Auto-ok ✓     │ │
│ │ [ Download CSV ▾ ]       │ │
│ └──────────────────────────┘ │
├──────────────────────────────┤
│  [Bills]   ( + Scan )  [⚙]   │
└──────────────────────────────┘

Phone Focus Review (one card, thumb-reachable bottom bar):
┌──────────────────────────────┐
│ 1 / 3  ·  Batch number       │
│ [    Wide upright crop    ]  │
│ Tap crop to zoom / full page │
│ Med Alpha · Exp 08/2028      │
│ AI: B101   2nd read: BI01    │
│ ┌────────────┐ ┌───────────┐ │
│ │ Use B101   │ │ Use BI01  │ │
│ └────────────┘ └───────────┘ │
│ [ Or type exact printed…   ] │
│ [ ← ]   [ Full bill ]  [ → ] │
└──────────────────────────────┘
```

### Every Current Click & Popup — and What Replaces It

**Current modals in `frontend/index.html` (5):**

| Current Modal | Replacement |
| --- | --- |
| `#cameraPermissionModal` | Remove proactive startup modal. Ask for camera permission only when the user actually taps **Scan** / **Take photo**; show inline fallback to Gallery if denied. |
| `#cameraModal` | On phone, offer **both** gallery multi-select and camera capture (native OS camera `capture="environment"` or streamlined live multi-shot viewfinder with an inline **“Done — process N pages”** button — no separate modal chrome/permission gate). |
| `#itemModal` (27-field form) | In Focus Review, edit **only the flagged field** inline beside its crop. Full 27-field editor stays accessible inside the **Full bill** drawer as a clean side-sheet. |
| `#previewModal` | Keep, accessible from `[Download CSV ▾] → Preview rows`, not forced before download. |
| `#supplierModal` | Inline drawer/editor in **Settings → Suppliers** (and optional quick-create link when a new GSTIN appears). Normal users never need to open it — suppliers are remembered automatically. |

**Current native browser popups in `frontend/app.js` (10):**

| Current Popup | Location | Replacement |
| --- | --- | --- |
| `confirm('Delete downloaded models…')` | `app.js:595` | Removed along with default on-device PaddleOCR (see Section 5). If opt-in local OCR remains, use an inline two-step confirm button (`Delete` → `Confirm delete`). |
| `window.prompt('Name for the new invoice group:', …)` | `app.js:1580` | Inline input inside the Full bill drawer’s page-management action bar. |
| `window.prompt('Merge into which group?…')` | `app.js:1596` | Proper dropdown/picker sheet showing thumbnail + supplier + invoice # + page count (no typing `"1"` or `"2"`). |
| `window.prompt('Exact printed <field>', …)` | `app.js:1786` | Inline text box right under the upright field crop in Focus Review (`Enter` saves & advances). |
| `window.confirm('Remove this medicine row…')` | `app.js:1810` | Immediate soft-delete with 6-second **Undo** toast (no blocking popup). |
| `window.confirm('Exact CSV preserves formula-like text…')` | `app.js:1894` | Split download button (`Download CSV` / `Exact MediVision CSV` / `Excel`). Show a subtle one-line badge next to `Exact MediVision CSV` inside the menu — no blocking popup on every export. |
| `window.confirm('Permanently delete this scan…')` | `app.js:1964` | Soft-delete to **Trash** (purged after 30 days) with instant **Undo** toast; permanent purge requires explicit inline confirmation in Trash. |
| `window.confirm('Delete this supplier profile?')` | `app.js:1998` | Inline confirm popover or Trash/Undo toast inside Settings → Suppliers. |
| `window.confirm('Delete saved column layout…')` | `app.js:2024` | Inline two-step button inside Settings → Saved layouts + Undo toast. |
| `window.confirm('Delete template…')` | `app.js:2065` | Inline two-step button inside Settings → Templates + Undo toast. |

**Other clicks eliminated on clean bills:**
- No clicking **Scan invoices** after adding photos (auto-starts after short 1s drop debounce or tapping **Done** in camera).
- No clicking **Group only** on home screen (move to advanced menu if still needed).
- No clicking **Verify with OCR** manually (verification runs automatically in the background).
- No clicking **Save header** when you haven’t changed a header field.
- No clicking **Confirm** on noisy warnings (`OCR_ROW_CONFLICT` on `item_name`, `MISSING_PTR` when not mapped by the export template, etc.).
- No clicking **✓ Approve** on clean bills (auto-approval handles clean bills; resolving the last doubtful card auto-approves flagged bills).
- No scrolling past **Device OCR settings** or **On-device PaddleOCR** install cards on the home screen.
- No clicking **Remember supplier** checkbox (always on automatically for valid GSTINs; can be edited/deleted in Settings).

---

## 2. Auto-Approval Policy (“Zero Silent Wrong Values”)

**Core invariant:** MediFlow may auto-approve a bill **only** when every required check passes with **independent, blind evidence**. A single Vision AI guess on a critical field is **never** enough to auto-approve, and **no second read may ever see the first read's value or hint**. Doubt always routes to Focus Review — never guess, never round silently, never copy an unrelated column.

**Rollout mode — Shadow Mode first:** Auto-approval launches strictly in **shadow mode** (`AUTO_APPROVE_MODE=shadow`). Eligible bills are marked `would_auto_approve = true` with their full evidence snapshot, **but still require manual operator approval**. The owner flips auto-approval live (`AUTO_APPROVE_MODE=on`) only after reviewing shadow results on real bills.

### Field Evidence Tiers

| Tier | Fields | Required Evidence to Auto-Approve | If Missing or Conflicting |
| --- | --- | --- | --- |
| **Critical — Identity** | `invoice_number`, `supplier_gstin`, `buyer_gstin` (when printed), `invoice_date` | Valid format (GSTIN mod-36 checksum passes; valid calendar date not in the future beyond 1 day) **AND** corroborated by at least one independent source: decoded e-invoice QR **or** targeted header crop second-read (Vision/Tesseract). Duplicate check against history passes. | Route to Focus Review with upright header crop. |
| **Critical — Row Money & Stock** | `batch_number`, `expiry_date`, `paid_quantity` / `invoice_quantity`, `bonus_quantity`, `billing_rate`, `ptr`, `mrp`, `net_amount` | (1) Valid format/range (`expiry_date` is valid date and not before `manufacturing_date`; numbers finite, non-negative; `net_amount ≤ qty × mrp + ₹0.02`; `ptr ≤ mrp`). (2) **Independent proof:** line math closes (`qty × billing_rate − disc == taxable` within ₹0.02; `taxable + GST == net` or `net == taxable` when pre-tax matches footer) **AND** for **non-math fields (`batch_number`, `expiry_date`)**, corroborated by an independent crop second-read (focused Vision/OCR agreeing verbatim, case-insensitive, preserving leading zeros & slashes). (3) Price ratio outlier check passes (`billing_rate / ptr` consistent across rows). (4) **Zero** unresolved disputes. | Route **only that field** to Focus Review beside its upright row crop. Do **not** auto-approve on a single Vision read of `batch_number` or `expiry_date`! |
| **Important — Header Totals & Columns** | `taxable_total`, `cgst_total`, `sgst_total`, `igst_total`, `round_off`, `invoice_total`, table column mapping | All row sums reconcile to printed footer totals within ₹0.02 (₹0.50 only when no `round_off` is printed). `CGST/SGST` and `IGST` are mutually exclusive per line and invoice. `round_off` is small (`|round_off| ≤ ₹1.00` unless explicitly corroborated). All mapped columns resolved cleanly (exact saved layout or zero ambiguous columns). | Route to Focus Review (missing pages, column mapping sheet, or total comparison crop). |
| **Soft — Catalog / Metadata** | `item_name`, `pack`, `manufacturer_name`, `hsn_code`, `material_code` | If mapped in the export template: `material_code` either printed verbatim on the bill **or** exact-matched via item master (with identical strength, form, and pack). `item_name` noise from whole-page OCR does **not** block auto-approval if master match is exact or row passed critical checks. | Never silently swap strength/pack; flag ambiguous master match as a 1-tap choice in Focus Review. |

### Hard Auto-Approval Gate (ALL must be true)

A bill moves to `status = "auto_approved"` **only if**:
1. Complete pages (`missing_pages == []`, `printed_row_count == len(items)` when printed, no serial gaps/repeats, QR `ItemCnt` matches when QR present).
2. All extraction batches succeeded (no `pending`, `running`, `failed`, or truncated outputs).
3. Zero duplicate uploads or duplicate `(supplier_gstin, invoice_number)` in non-deleted history.
4. Known or valid supplier (`supplier_gstin` checksum valid) and **zero** unmapped/ambiguous table columns.
5. Every **template-mapped** export column that is required (e.g., `Qty`, `Invoice number`, `Batch`, `Expiry`, `Net Amount`) is populated and valid — no blank export quantities, no `INVALID_NUMBER`, no `ITEM_CODE_IS_HSN`.
6. Every **Critical** field passed its independent evidence check (QR / arithmetic proof / second-read crop agreement).
7. Every **Important** total & GST reconciliation check passed (`CGST/SGST` XOR `IGST`, footer totals match).
8. Zero open `review` or `error` issues and zero unconfirmed ambiguous master-list matches.
9. Bill has ≥ 1 medicine row and was **not** modified by an unverified fallback heuristic.

**Provenance & Audit:** Record `approval_mode` (`"auto"` vs `"operator"`), the exact evidence snapshot (QR match, math proofs, second-read crop agreement, master-match tier), and the model/provider version on `approval_records`. Any later edit to the bill, supplier template, or item master mapping re-runs validation and revokes approval if any gate breaks.

**Extra safeguards for batch, expiry, quantity, and price:**
- **Blind second reads:** Every crop second-read (for `batch_number`, `expiry_date`, header fields, or disputed money cells) receives **only** the upright image crop and column labels — **never** the first answer, serial/batch hint, or candidate value. (Note: `row_reread.py` currently passes `row_hint` with `batch=...` — remove that in Phase 3 when implementing blind second reads.)
- **Expiry date:** Valid calendar month/year, not before `manufacturing_date`, not already expired > 0 months ago without operator confirmation (expired/near-expiry stock is a real pharma risk), and confirmed by 2-pass agreement.
- **Batch number:** Cannot match a date pattern, cannot equal `expiry_date` or `manufacturer_name`, preserves exact casing/leading zeros. Because math cannot catch a typo in a batch code (e.g., `B101` vs `BI01`), require **blind 2-pass agreement** (full-page read + independent crop read that is never shown the first answer, or clean OCR cell anchored to that batch column) — otherwise show the crop!
- **Quantity:** Paid vs. bonus must be explicit, or copied from `invoice_quantity` **only when** there is clearly no free/bonus/scheme column or wording **AND** both line math and printed quantity totals agree. Cross-check against printed `Total Qty` footer when present, plus `qty × rate − disc == taxable`.
- **Price (`billing_rate`, `ptr`, `pts`, `mrp`, `net_amount`):** `billing_rate`, `ptr`, and `mrp` must satisfy sanity ordering (`0 < billing_rate <= mrp`, `0 < ptr <= mrp`, `ptr` not equal to `rate × qty` line total). Exact Decimal math (`MONEY_TOLERANCE = ₹0.02`) must hold row-by-row and against the invoice footer.

**If a bill has 1 doubtful field:** Show **only that 1 field** (never the whole 27-column table) right next to its upright photo crop. When the user picks a value or types the printed text, re-run checks immediately; if clean, auto-approve and surface **Download CSV**.

---

## 3. Medicine Name Matching Against Your Item Master List

### Data Model & Import
- New `item_master` table (uploaded via CSV or XLSX in **Settings → Item Master**; supports re-upload/upsert without losing learned supplier aliases):
  - `item_code` (required, unique — exact string, preserves leading zeros)
  - `item_name` (required)
  - `strength` (optional column; also parsed deterministically from `item_name`)
  - `dosage_form` (optional; parsed from `item_name`)
  - `pack_size` (optional; parsed from `item_name`)
  - `hsn_code`, `manufacturer`, `gst_rate`, `mrp` (optional, used as corroborating signals — never overrides printed invoice values)
- New `item_aliases` table keyed by `(supplier_gstin, normalized_printed_name, parsed_strength, parsed_pack)` → `item_code`, `confirmed_by`, `confirmed_at`.
  - Learned **only** when an operator explicitly confirms a match on a bill. Never auto-learned from unverified AI output.

### Structured Token Parsing (No Fuzzy Blending of Strengths/Packs)

Before scoring any candidate, parse both the **invoice line** and every **master item** into separate structured components:
1. **Strength tokens** (normalized to canonical units, e.g., `500mg`, `650mg`, `0.5mg` ≠ `5mg`, `100mcg`, `5ml`, `10%`, `400/200mg` combo preserved as sorted/ordered pair).
2. **Variant / release modifiers** (`SR`, `ER`, `XR`, `CR`, `DR`, `DT`, `MD`, `OD`, `DS`, `HS`, `IV`, `IM`, `Plus`, `Forte`, `H`, `AM`, `CV`, `TZ`, `OZ`, `Ped`, `Kid`, `Jr`).
3. **Dosage form** (`Tab`, `Cap`, `Syp`, `Susp`, `Inj`, `Vial`, `Amp`, `Cream`, `Oint`, `Gel`, `Drop`, `Spray`, `Inh`, `Powder`, `Sachet`, `Respule`, `Soap`, `Lotion`).
4. **Pack size** (`10T`/`10's`/`1x10` → `10` units; `15T` → `15` units; `100ml` → `100ml`; `30g` → `30g`).
5. **Base drug/brand name** (remaining words after stripping punctuation and the tokens above).

### Matching Rules & Hard Safety Invariants

| Match Tier | Condition | Action |
| --- | --- | --- |
| **Tier 1 — Auto-fill (Exact)** | Printed `material_code` matches `item_master.item_code` verbatim **and** strength/pack do not contradict, **OR** confirmed `item_alias` exists for this `(supplier_gstin, printed_name, strength, pack)`, **OR** base name + strength + variant + form + pack all match a **single unique** master entry (case/punctuation-insensitive). | Auto-fill `item_code` (and mark provenance `master_exact`). Safe for auto-approval. |
| **Tier 2 — Hard Block (Mismatch)** | Candidate shares base name, **but** any **strength token**, **variant modifier** (`Plus`/`Forte`/`SR`/`DT`/etc.), **dosage form** (`Tab` vs `Syp`), or **pack size** (`10` vs `15`, `60ml` vs `100ml`) **differs** — **or** one side specifies a strength/variant/pack that the other side omits when multiple SKUs share that base name. | **NEVER auto-fill or silently swap.** Even if string similarity is 98% (e.g., `Dolo 500` vs `Dolo 650`, `Pan 40` vs `Pan D`, `Amox 1x10` vs `Amox 1x15`). |
| **Tier 3 — Suggest Only (Focus Review)** | Base name fuzzy match (or unique base-name match where strength/pack wasn't printed on the bill at all), OR two+ master candidates tie. | Show top 1–3 candidates side-by-side with the **upright row crop**, highlighting strength & pack in bold. One click confirms (and optionally remembers the alias for that supplier GSTIN). Never auto-approved until confirmed. |
| **Tier 4 — Unmatched** | No confident candidate. | Leave `material_code` blank; show in Focus Review with quick search over the master list + **“Skip / leave blank”** + **“Not in my master list”**. |

**Additional invariants:**
- Master list matching **never** alters printed invoice `batch_number`, `expiry_date`, `mrp`, `ptr`, `billing_rate`, `qty`, or `net_amount`.
- If a bill's printed `mrp` differs dramatically (> 25%) from the master item's reference `mrp`, flag for a quick sanity check (could mean wrong SKU or MRP revision — never silently overwrite).

---

## 4. Accuracy Scorecard (`tests/local_fixtures`, Never Committed)

Current state: `tests/local_fixtures/` is already gitignored and holds **2 sets** (`manifest.json`: 4 pages / 3 expected bills; `sectioned/manifest.json`: 2 pages / 1 expected bill — **6 pages, 4 bills total**). That is a good smoke gate, **but far too small** to prove zero false auto-approvals.

### Target Scorecard Metrics

| Metric | Definition | Target / Release Gate |
| --- | --- | --- |
| **False Auto-Approval Count & Rate** *(top safety KPI)* | Number of **wrong** reference field values (especially critical: `invoice_number`, `supplier_gstin`, `buyer_gstin`, `batch_number`, `expiry_date`, `paid_quantity`, `billing_rate`, `ptr`, `mrp`, `net_amount`, `invoice_total`, `item_code`) inside bills that were **auto-approved**. | **STRICTLY `0`** (any > 0 fails the release gate). |
| **Field Accuracy (Overall & by Group)** | Exact match rate (Decimal equality for numeric fields; exact uppercase/trimmed for IDs/batches; normalized calendar date for dates) across: Header IDs, Batch/Expiry, Quantities, Prices/Taxes/Totals, Master `item_code`. | ≥ 99% on extracted critical fields before auto-approval; 100% of errors caught and routed to Focus Review. |
| **Missing / Extra Row & Group Errors** | Missing invoices, falsely merged/split bills, missing rows, extra subtotal/header rows. | `0` silent missing/extra rows on auto-approved bills. |
| **Auto-Approval Rate** | % of clean, complete real bills that pass all gates with **0 human edits**. | Measure baseline first; push toward ≥ 70–85% on clean scans without ever raising False Auto-Approvals above `0`. |
| **Review Burden** | Mean flagged fields per non-auto-approved bill. | Downward trend; target ≤ 2–3 focused cards when a bill is flagged. |
| **Clicks per Bill** | Clean bill: from adding photos to CSV downloaded. Flagged bill: add photos + resolve cards + download. Measured via scripted UI/Playwright harness on local fixtures. | **Clean bill: `2` clicks.** Flagged bill: `2 + N` (1 tap per doubtful field with suggested value). |
| **Time per Bill (Wall-Clock)** | Broken down into: Upload/Preprocess + Orientation + Verification/OCR + AI extraction + Master match + Human review (seconds). Also track **AI tokens & API calls per bill**. | Cut redundant waits (no 23 MB WASM + 90s/page browser OCR on the hot path); target < 15–25s automatic processing for a 1–2 page bill, < 45s for 5 pages. |
| **Master Match Safety** | Wrong `item_code` auto-filled (especially strength/pack mismatch). | **STRICTLY `0`.** |

### Extending `tests/benchmark_golden.py` (Offline + Recorded Replay)
- Keep `tests/local_fixtures/` **strictly gitignored and out of Docker/shared archives**.
- Add a scorecard JSON output (saved to `tests/local_fixtures/scorecards/<date>-<tag>.json`, never committed) reporting:
  - Per-bill: `auto_approved`, `wrong_fields`, `wrong_auto_approved` (**gate killer**), `flagged_fields`, `clicks_simulated`, `latency_ms` by stage, `ai_calls`, `tokens_used`, `master_match_tier_counts`.
  - Aggregate diff vs. baseline: regressions fail CI/local check immediately.
- **Recommended fixture expansion (you provide privately into `tests/local_fixtures/`):** grow from 4 bills to **20–30 real bills** covering:
  - Single-page & 3–5 page bills (portrait + rotated 90°/180°/270°)
  - Discounted bills, scheme/free-bonus bills, pre-tax vs. post-tax `net_amount` columns
  - Intra-state (`CGST+SGST`) and inter-state (`IGST`) bills
  - Bills with e-invoice QR codes (clear & slightly blurry)
  - Mixed-supplier stack uploaded together in one session
  - At least 3–5 intentionally **bad** inputs (missing page, blurry batch digit, same-name medicine with two strengths/packs, partial cut-off edge) to confirm **auto-approval rejects them**.
- Add a separate **manual, opt-in live eval command** (never run in `pytest`) to replay those fixtures against a chosen AI provider when benchmarking prompt/model changes, recording frozen responses back into `tests/local_fixtures/` so normal regression runs stay 100% offline.

---

## 5. Keep / Rewrite / Delete Matrix

### Keep (Working Core)
- `backend/validation.py` — `Decimal` math, GSTIN checksum, date/expiry checks, outlier checks (add `CGST/SGST` XOR `IGST` rule and single-qty promotion rule).
- `backend/grouping.py` — deterministic identity grouping (never merges conflicting GSTINs/invoices).
- `backend/dedup.py` — conservative duplicate row flagging (never silently deletes).
- `backend/einvoice_qr.py` — local `zxing-cpp` QR decoder & corroboration (already marks signature unchecked).
- `backend/critical_fields.py` — raw-preserving identifier logic, GSTIN mod-36 checksum, calendar date validation, crop saving.
- `backend/column_mapper.py` + `invoice_layouts` table — exact positional column mapping & saved layouts.
- `backend/csv_engine.py` — `.csv` / `.xlsx` template parsing, formula-safe CSV, text-only XLSX, exact MediVision CSV (fix duplicate-header collision & `round_off == tax_total` silent blanking).
- `backend/preprocess.py` & `backend/orientation.py` — original preservation, EXIF transpose, Tesseract orientation check (add memory guard / downscale streaming so Render Free won't OOM).
- `backend/supplier_memory.py` — automatic supplier recognition & approval-time learning (extend with `item_aliases`).
- `backend/review_policy.py` — single source of truth for blocking codes.
- `frontend/theme.js`, `frontend/login.html`/`login.js`, `frontend/manifest.webmanifest`.

### Rewrite / Split
- `backend/pipeline.py` (2,023 lines) → split into small modules: `ingest.py`, `extract.py`, `verify.py` (auto-approval gate), `review_ops.py` (move/split/merge/edits), `validation_runner.py`. Remove hardcoded HSN/supplier-specific regex hacks once `item_master` + column mapper cover them.
- `backend/app.py` (1,921 lines) → split FastAPI routers (`auth_routes.py`, `bills_routes.py`, `settings_routes.py`, `export_routes.py`, `sync_routes.py`). Fix `export_group_route` single-transaction locking, `acknowledge_issue_route` `require_editable()`, async `POST /api/sessions`, and periodic retention cleanup.
- `backend/auth.py` → hash session IDs (SHA-256) in SQLite, revalidate `AUTH_USERS_JSON` on session lookup (revocation/role change takes effect immediately), stop trusting `X-Forwarded-Host` unless `TRUST_PROXY_HEADERS=true`, reject missing `Origin` on unsafe methods (or add CSRF token/double-submit if non-browser clients aren't needed), cap failed-login bucket size, align `render.yaml` proxy env var.
- `backend/db.py` → set `PRAGMA journal_mode=WAL;` once in `init_db()` instead of every `get_conn()`; exclude `auth_sessions` from `/api/backup/db`; add tables for `item_master`, `item_aliases`, soft-delete `deleted_at`, and `approval_records.approval_mode` + `evidence_snapshot_json`.
- `backend/ai_client.py` → non-blocking retry/rate-limit scheduling (never `time.sleep(70)` inside the 2-thread global worker pool), always persist `provider`/`model`/`finish_reason`/HTTP status on failed batches, clean structured JSON truncation recovery.
- `backend/row_reread.py` → generalize into the **targeted second-read crop verifier** (supports header fields + `batch_number`/`expiry_date`/disputed cells; respects configured per-invoice cap cleanly; batches small crops where supported to cut latency/cost).
- `backend/sync_vault.py` & `frontend/local-vault.js` → **Decision needed** (see Open Questions): if kept for Render Free demo, restrict operators from mutating shared `suppliers`/`templates`/`layouts` or forging `approved`/`acknowledged` rows; scope `duplicate_of_item_id` checks to the owner's groups; parse ISO timestamps as timezone-aware datetimes; clear local vault on logout (or make backup export/import manual/encrypted); handle >16 MB gracefully with visible warnings. **Better long-term:** move to persistent disk (`render.persistent.yaml`) and demote `local-vault.js` to an explicit manual backup/restore tool in Admin Settings.
- `frontend/app.js` (2,140 lines) → split into small ES modules (`api.js`, `inbox.js`, `focus-review.js`, `full-bill.js`, `settings.js`, `camera.js`, `ui.js`) implementing the 3-screen 2-click UX with zero `window.prompt()`/`window.confirm()`.

### Delete (or Remove from Default Path)
- **Slow on-device PaddleOCR (`frontend/ocr/*`, `frontend/ocr-dist/`, `scripts/copy-ort-wasm.mjs`, `vite.config.js`, `package.json` OCR deps):**
  - *Approved policy:* **Keep until replaced & proven.** Only remove browser PaddleOCR **after** the replacement (server-side **Tesseract** + **e-invoice QR** + **blind upright crop second-reads**) scores **at least as well** on the `tests/local_fixtures` scorecard. Once parity or better is verified, delete `frontend/ocr/*`, `vite`, `@paddleocr/paddleocr-js`, `onnxruntime-web`, and the Node build step from Docker.
- **Legacy `POST /api/extract`** (`backend/app.py:1842`) — bypasses persistence, validation, approval, and audit. (Migrate `smoke_test.py` tests to `/api/sessions` first.)
- **Dead / shim files:** `backend/ocr_engine.py`, `backend/ocr/reconciliation.py`, `backend/ocr/paddle_engine.py` (unless you decide to keep a server Paddle option), unused `CRITICAL_FIELD_CROP_PROMPT` (`prompts.py:145`), unused `verify_critical_fields_for_photo` (`critical_fields.py:287`), unused `<datalist id="dateFormats">` (`index.html:325`).
- **Clutter & stale docs:** empty dirs `library-read-x03ryqrt/` and `library-read-zv3dcm8u/`, stale `MEDIFLOW_AUDIT.md`, duplicate `GEMINI_MAX_COMPLETION_TOKENS` line in `.env`, hardcoded `v0.2` version strings (unify to one version constant).
- **Old `.pytest_cache/*.webp` & orphaned `data/photos/` files:** audit separately with you and clean up only after explicit approval (we didn't touch them).
- **Supplier-specific regex hacks** in `backend/ocr/discount_table.py` and `backend/pipeline.py` (e.g., `FG\d{6}`, hardcoded HSN prefixes) — replace gradually once the scorecard proves the generic grid + master-list + crop-verify flow beats them.

---

## 6. Small, Usable, Testable Phases

Every phase ships working software, leaves `pytest` green, and is gated by the `tests/local_fixtures` scorecard where extraction/validation changes.

### Phase 0 — Security & Integrity First (current hosting kept; no existing data/files deleted)
- **Fixes:**
  - **Admin-only shared config:** Restrict `POST`/`PUT`/`DELETE` on `/api/suppliers`, `/api/templates`, `/api/layouts`, `PUT /api/groups/{id}/layouts/{pid}` with `remember=true`, and approval-time `learn_from_approval` to `admin` only. Operators can still read/use them to scan, review, and export their own bills.
  - **Secure `backend/sync_vault.py` & `frontend/local-vault.js`:** Keep auto-restore working for current hosting (Render Free), while blocking operators from writing shared tables (`suppliers`, `templates`, `layouts`), preventing forging `approved`/`exported` bills or `acknowledged=1` on `CORRECTION_REQUIRED` issues, validating restored JSON/enum fields, scoping `known_items` to `allowed_groups`, parsing ISO `updated_at` as timezone-aware datetimes (blocking future timestamps), clearing IndexedDB on logout, and surfacing >16 MB / save errors in UI.
  - **Harden `backend/auth.py`:** SHA-256 hash stored `sid`, revalidate `AUTH_USERS_JSON` (existence, role, name, password fingerprint) on session lookup, honor `X-Forwarded-Host` only when `TRUST_PROXY_HEADERS=true`, reject `Sec-Fetch-Site: cross-site`, cap failed-login bucket size, set `TRUST_PROXY_HEADERS: "true"` in `render.yaml`, and strip `auth_sessions` from `/api/backup/db`.
  - **DB/route/export integrity:** Move `PRAGMA journal_mode=WAL;` to `init_db()`, run `export_group_route` validation + archival in a single write transaction on one connection, add `require_editable()` to `acknowledge_issue_route`, persist `provider`/`model` on failed `extraction_batches`, fix `csv_engine.py` `round_off` silent blanking to match `abs(round_off) > 1`, reject duplicate headers on template upload, default download format to **Exact MediVision CSV** for MediVision templates, align `.env.example` defaults (`EXTRACTION_MODE=grid`, timeout `60`), unify version string to `0.6.0`.
  - **No deletions:** Leave all existing DB rows, orphaned photos, `.pytest_cache/*.webp`, `library-read-*`, and `MEDIFLOW_AUDIT.md` untouched.
- **Exit check:** All existing + new Phase 0 security tests pass (operator gets `403` on shared writes and cannot poison shared data or forge approvals via `/api/sync/restore`, revoked/demoted users lose access immediately, DB backup contains no session rows, cross-origin/spoofed host blocked).

### Phase 1 — Scorecard & Pending-Check Fixes
- Extend `tests/benchmark_golden.py` to emit the full scorecard (field accuracy by tier, **wrong auto-approved count = 0**, review burden, latency, calls/tokens, simulated clicks).
- Record **baseline** scorecard on `tests/local_fixtures/` (and any extra private bills you add).
- Fix the 4 pending check root causes:
  1. `CGST/SGST` XOR `IGST` rule + cleaner tax-base check (`ITEM_TAX_SUM_MISMATCH` / `TAX_RATE_MISMATCH`).
  2. Auto-derive `paid_quantity = invoice_quantity` **only** when there is clearly no bonus/free/scheme column or wording **AND** line math and quantity totals agree (`EMPTY_EXPORT_QUANTITY`).
  3. Non-blocking retry/rate-limit handling in `ai_client.py` + always save failed batch metadata + auto-retry truncation once (`BATCH_FAILED`).
  4. Clearer **“Add missing page”** guidance (`MISSING_PAGES`).
  5. Unify `row_reread.py` cap with config/UI.
- **Exit check:** Baseline vs. Phase 1 scorecard shows zero regressions and sharp drops in `EMPTY_EXPORT_QUANTITY`, `ITEM_TAX_SUM_MISMATCH`, and `BATCH_FAILED`.

### Phase 2 — Item Master & Safe Matching Engine
- Add `item_master` and `item_aliases` migrations + CSV/XLSX importer (API + simple Settings tab).
- Implement deterministic parser for strength tokens, variant modifiers (`Plus`/`Forte`/`SR`/`DT`/etc.), dosage form, and pack size.
- Implement Tier 1–4 matching + hard safety invariant (never swap strength/form/pack).
- Unit tests covering classic pharma traps (`500mg` vs `650mg`, `40` vs `40-D`, `Tab` vs `Syp`, `1x10` vs `1x15`, `0.5%` vs `5%`, `SR` vs plain, alias learning only after operator confirmation).
- **Exit check:** 0 wrong auto-filled `item_code`s on synthetic trap suite + `tests/local_fixtures` scorecard.

### Phase 3 — Auto-Approval Gate & Targeted Second-Read Evidence
- **Do not remove** on-device PaddleOCR until the replacement (server Tesseract + QR + **blind** upright crop second-reads) scores **at least as well** on the `tests/local_fixtures` scorecard.
- Implement the Tiered Auto-Approval Gate from Section 2 in **shadow mode** (`AUTO_APPROVE_MODE=shadow`, `would_auto_approve` flag + `approval_mode='auto'|'operator'` + `evidence_snapshot_json`; still requires operator approval until owner flips it live).
- Make all second-reads strictly **blind** (remove `row_hint` containing first-read `batch_number` from `row_reread.py`; send only upright crop + column titles).
- Always run `POST /api/sessions` asynchronously through `scan_jobs` so background progress & cancellation work uniformly.
- **Exit check:** On `tests/local_fixtures/` (ideally expanded to 20–30 bills including bad bills), **`wrong_auto_approved == 0`** in shadow mode, replacement OCR/verification ≥ PaddleOCR baseline, and parity gate recorded before removing PaddleOCR.

### Phase 4 — New 3-Screen, 2-Click Frontend (Desktop + Phone)
- Replace `frontend/app.js` + `index.html` with the clean modular UI:
  1. **Inbox / Bills** (auto-start on photo add, Ready vs Needs You vs Processing/Failed, 1-click **Download CSV**, Download all ready).
  2. **Focus Review** (one doubtful field at a time beside its high-res upright crop, one-tap choice or inline input, Enter advances, auto-approves on final fix, expandable Full Bill drawer).
  3. **Settings** (Item Master, Suppliers, Templates, Saved Layouts, Admin Backups).
- Eliminate all 10 `window.prompt()`/`window.confirm()` popups and proactive camera permission popup; use Undo toasts and Trash soft-delete.
- **Exit check:** End-to-end check on desktop & phone viewports: clean bill = **2 clicks** (add photos → Download CSV); flagged bill = `2 + N` clicks; keyboard-fast on desktop, thumb-friendly on phone.

### Phase 5 — Cleanup, Modularization & Persistent Deployment
- Split `pipeline.py` and `app.py` into clean small modules (no behavior changes, guarded by tests + scorecard).
- Delete legacy `/api/extract`, dead shims, unused prompts/helpers, and `frontend/ocr*` (only once Phase 3 scorecard gate passes; simplifies Dockerfile to Python-only!).
- Add periodic retention cleanup task + orphan-file cleanup tool (dry-run mode first) and clean up legacy artifacts only after explicit owner approval.
- Re-evaluate persistent disk (`render.persistent.yaml` or equivalent durable disk) once ready; keep current hosting until then.
- **Exit check:** Single-stage smaller Docker build passes, backup/restore drill passes with photos + DB (no active auth SIDs), scorecard matches or beats Phase 4.

---

## 7. Remaining Open Questions

Decided on 2027-01-02: PaddleOCR stays until replacement matches/beats it on the scorecard (#1); auto-approval launches in shadow mode (#2); second reads must be blind (#3); quantity promotion requires no free/scheme cues plus matching line & total quantities (#4); admin-only shared config (#5); current hosting kept + sync vault secured (#6); MediVision template defaults to Exact MediVision CSV (#7); phones support both gallery multi-select and camera (#8); no existing data/files deleted yet (#9).

Still open before Phase 1–3:
1. **Item master format:** What columns does your actual item master CSV/Excel have (e.g., `Item_Code`, `Item_Name`, `Pack`, `MRP`, `HSN`, `Manufacturer`)? Does it list strength separately or inside `Item_Name`?
2. **More private benchmark bills:** Can you add 15–25 more real bills (including rotated, discounted, multi-page, mixed-supplier, and 1–2 missing-page/blurry examples) to `tests/local_fixtures/` before Phase 3 so the zero-wrong-auto-approval gate and PaddleOCR-removal gate are meaningful?
3. **AI provider priority & budget:** Should Phase 1–3 retry/rate-limit budgets and blind crop second-reads target **Gemini paid**, **Gemini free tier**, or another provider?
4. **Auto-approval flip-live bar:** How many consecutive clean real bills in shadow mode with `0` wrong `would_auto_approve` values do you want before turning auto-approval on?
5. **Cleanup timing:** When do you want to approve cleanup of the 121 stale `tester` sessions, 4 orphaned photo pairs, 5 `.webp` files in `.pytest_cache/`, and stray empty folders?

