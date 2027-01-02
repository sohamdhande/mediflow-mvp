from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DocType = Literal[
    "invoice_header",
    "medicine_table",
    "continuation",
    "totals",
    "terms",
    "signature_footer",
    "delivery_doc",
    "unrelated",
    "unknown",
]


def _scalar_to_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (dict, list)):
        raise ValueError("Expected a scalar field.")
    text = str(value).strip()
    return text if text != "" else None


def _norm_confidence(value: Any) -> dict[str, float]:
    if isinstance(value, dict):
        out: dict[str, float] = {}
        for k, v in value.items():
            try:
                num = float(v)
                out[str(k)] = max(0.0, min(1.0, num))
            except (TypeError, ValueError):
                continue
        return out
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return {"overall": max(0.0, min(1.0, float(value)))}
    if isinstance(value, str):
        label = value.strip().lower()
        mapping = {"high": 0.9, "medium": 0.7, "med": 0.7, "moderate": 0.7, "low": 0.4}
        if label in mapping:
            return {"overall": mapping[label]}
        try:
            return {"overall": max(0.0, min(1.0, float(label)))}
        except ValueError:
            return {}
    return {}


def _norm_warnings(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, list):
        return [str(x).strip() for x in value if x is not None and str(x).strip()]
    return []


def _to_int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        text = str(value).strip()
        if not text:
            return None
        number = float(text)
        return int(number) if number.is_integer() else None
    except (TypeError, ValueError, OverflowError):
        return None


def _split_page_label(data: Any) -> Any:
    """Recognize printed pagination only in page metadata, never invoice IDs."""
    if not isinstance(data, dict):
        return data
    value = data.get("page_number")
    if not isinstance(value, str):
        return data
    match = re.fullmatch(r"\s*(?:page(?:\s*no\.?)?\s*:?\s*)?(\d{1,5})\s*(?:/|of)\s*(\d{1,5})\s*", value, re.I)
    if not match:
        return data
    page, total = map(int, match.groups())
    explicit = data.get("total_pages")
    if page > total or (explicit not in (None, "") and _to_int_or_none(explicit) != total):
        raise ValueError("Conflicting printed page count.")
    return {**data, "page_number": page, "total_pages": total}


class PageIdentityOutput(BaseModel):
    """Strict schema for Stage 2 + Stage 3 (Classification & Invoice Identity)."""

    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)

    photo_index: int
    doc_type: DocType = "unknown"
    classification_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    has_medicine_rows: bool = False
    supplier_name: str | None = None
    supplier_gstin: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    buyer_name: str | None = None
    buyer_gstin: str | None = None
    order_number: str | None = None
    irn: str | None = None
    _normalize_page_label = model_validator(mode="before")(_split_page_label)

    page_number: int | None = Field(default=None, ge=1, le=10000)
    total_pages: int | None = Field(default=None, ge=1, le=10000)
    confidence: dict[str, float] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)

    @field_validator(
        "supplier_name",
        "supplier_gstin",
        "invoice_number",
        "invoice_date",
        "buyer_name",
        "buyer_gstin",
        "order_number",
        "irn",
        mode="before",
    )
    @classmethod
    def norm_str(cls, v: Any) -> str | None:
        return _scalar_to_str(v)

    @field_validator("page_number", "total_pages", mode="before")
    @classmethod
    def norm_int(cls, v: Any) -> int | None:
        return _to_int_or_none(v)

    @field_validator("confidence", mode="before")
    @classmethod
    def norm_conf(cls, v: Any) -> dict[str, float]:
        return _norm_confidence(v)

    @field_validator("warnings", mode="before")
    @classmethod
    def norm_warn(cls, v: Any) -> list[str]:
        return _norm_warnings(v)


class IdentityBatchResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)
    pages: list[PageIdentityOutput] = Field(min_length=1)
    warnings: list[str] = Field(default_factory=list)


class ExtractedHeader(BaseModel):
    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)

    supplier_name: str | None = None
    supplier_gstin: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    due_date: str | None = None
    buyer_name: str | None = None
    buyer_gstin: str | None = None
    buyer_code: str | None = None
    place_of_supply: str | None = None
    order_number: str | None = None
    irn: str | None = None
    taxable_total: str | None = None
    cgst_total: str | None = None
    sgst_total: str | None = None
    igst_total: str | None = None
    round_off: str | None = None
    invoice_total: str | None = None

    @field_validator("*", mode="before")
    @classmethod
    def norm_all(cls, v: Any) -> str | None:
        return _scalar_to_str(v)


class ExtractedMedicineRow(BaseModel):
    """Strict schema for Stage 4 (Medicine Table Extraction)."""

    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)

    source_page: int | None = Field(default=None, ge=1, le=10000)
    row_number: int | None = Field(default=None, ge=1, le=1000000)
    material_code: str | None = None
    item_name: str | None = None
    hsn_code: str | None = None
    pack: str | None = None
    manufacturer_name: str | None = None
    batch_number: str | None = None
    manufacturing_date: str | None = None
    expiry_date: str | None = None
    invoice_quantity: str | None = None
    paid_quantity: str | None = None
    bonus_quantity: str | None = None
    purchase_rate: str | None = None
    billing_rate: str | None = None
    ptr: str | None = None
    pts: str | None = None
    mrp: str | None = None
    discount_percent: str | None = None
    discount_amount: str | None = None
    taxable_value: str | None = None
    cgst_rate: str | None = None
    cgst_amount: str | None = None
    sgst_rate: str | None = None
    sgst_amount: str | None = None
    igst_rate: str | None = None
    igst_amount: str | None = None
    net_amount: str | None = None
    confidence: dict[str, float] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)

    @field_validator("source_page", "row_number", mode="before")
    @classmethod
    def norm_ints(cls, v: Any) -> int | None:
        return _to_int_or_none(v)

    @field_validator(
        "material_code",
        "item_name",
        "hsn_code",
        "pack",
        "manufacturer_name",
        "batch_number",
        "manufacturing_date",
        "expiry_date",
        "invoice_quantity",
        "paid_quantity",
        "bonus_quantity",
        "purchase_rate",
        "billing_rate",
        "ptr",
        "pts",
        "mrp",
        "discount_percent",
        "discount_amount",
        "taxable_value",
        "cgst_rate",
        "cgst_amount",
        "sgst_rate",
        "sgst_amount",
        "igst_rate",
        "igst_amount",
        "net_amount",
        mode="before",
    )
    @classmethod
    def norm_scalars(cls, v: Any) -> str | None:
        return _scalar_to_str(v)

    @field_validator("confidence", mode="before")
    @classmethod
    def norm_conf(cls, v: Any) -> dict[str, float]:
        return _norm_confidence(v)

    @field_validator("warnings", mode="before")
    @classmethod
    def norm_warn(cls, v: Any) -> list[str]:
        return _norm_warnings(v)


class MedicineBatchResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)

    header: ExtractedHeader = Field(default_factory=ExtractedHeader)
    items: list[ExtractedMedicineRow]
    warnings: list[str] = Field(default_factory=list)
    continues_from_previous_page: bool = False
    continues_to_next_page: bool = False


class SinglePageResponse(MedicineBatchResponse):
    """Read the identity and medicine table together for exactly one photo."""

    doc_type: DocType
    _normalize_page_label = model_validator(mode="before")(_split_page_label)

    page_number: int | None = Field(default=None, ge=1, le=10000)
    total_pages: int | None = Field(default=None, ge=1, le=10000)
    header: ExtractedHeader
    printed_row_count: int | None = Field(default=None, ge=0, le=10000)

    @model_validator(mode="after")
    def check_document(self):
        if self.items and self.doc_type in ("delivery_doc", "unrelated"):
            raise ValueError("Invoice rows cannot be discarded as non-invoice content.")
        return self

    def identity(self) -> PageIdentityOutput:
        return PageIdentityOutput(
            photo_index=1, doc_type=self.doc_type, has_medicine_rows=bool(self.items),
            page_number=self.page_number, total_pages=self.total_pages,
            **self.header.model_dump(),
        )


# --- API Request Models ---

class MovePageRequest(BaseModel):
    photo_id: str
    target_group_id: str


class SplitGroupRequest(BaseModel):
    photo_ids: list[str] = Field(min_length=1)
    label: str | None = None


class MergeGroupsRequest(BaseModel):
    source_group_id: str
    target_group_id: str


class ReorderPagesRequest(BaseModel):
    photo_ids: list[str] = Field(min_length=1)


class SetPageRoleRequest(BaseModel):
    role: Literal["invoice_page", "attachment", "non_invoice"]


class CreateGroupRequest(BaseModel):
    label: str | None = None
    photo_ids: list[str] = Field(default_factory=list)


class UpdateHeaderRequest(BaseModel):
    supplier_name: str | None = None
    supplier_gstin: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    due_date: str | None = None
    buyer_name: str | None = None
    buyer_gstin: str | None = None
    buyer_code: str | None = None
    place_of_supply: str | None = None
    order_number: str | None = None
    irn: str | None = None
    taxable_total: str | None = None
    cgst_total: str | None = None
    sgst_total: str | None = None
    igst_total: str | None = None
    round_off: str | None = None
    invoice_total: str | None = None


class MedicineItemPayload(BaseModel):
    source_page: int | None = Field(default=None, ge=1, le=10000)
    source_photo_id: str | None = None
    row_number: int | None = Field(default=None, ge=1, le=1000000)
    material_code: str | None = None
    item_name: str | None = None
    hsn_code: str | None = None
    pack: str | None = None
    manufacturer_name: str | None = None
    batch_number: str | None = None
    manufacturing_date: str | None = None
    expiry_date: str | None = None
    invoice_quantity: str | None = None
    paid_quantity: str | None = None
    bonus_quantity: str | None = None
    purchase_rate: str | None = None
    billing_rate: str | None = None
    ptr: str | None = None
    pts: str | None = None
    mrp: str | None = None
    discount_percent: str | None = None
    discount_amount: str | None = None
    taxable_value: str | None = None
    cgst_rate: str | None = None
    cgst_amount: str | None = None
    sgst_rate: str | None = None
    sgst_amount: str | None = None
    igst_rate: str | None = None
    igst_amount: str | None = None
    net_amount: str | None = None


class ApproveGroupRequest(BaseModel):
    notes: str | None = None
    remember_supplier: bool = True


class ApplySupplierRequest(BaseModel):
    supplier_id: str = Field(min_length=1)


class SaveTemplateMappingRequest(BaseModel):
    name: str | None = None
    supplier_id: str | None = None
    mapping: dict[str, str]
    date_format: str | None = None
    encoding: str = "utf-8-sig"
    format_options: dict[str, Any] | None = None
    is_default: bool | None = None


class SupplierProfileRequest(BaseModel):
    name: str = Field(min_length=1)
    gstin: str | None = None
    layout_notes: str | None = None
    default_date_format: str | None = None
    default_template_id: str | None = None
    scheme_rules: dict[str, Any] = Field(default_factory=dict)
    validation_rules: dict[str, Any] = Field(default_factory=dict)
    product_code_map: dict[str, str] = Field(default_factory=dict)



class TableGridResponse(BaseModel):
    """A rectangular transcription. Column positions, including blanks, are significant."""
    doc_type: DocType
    page_number: int | None = Field(default=None, ge=1, le=10000)
    total_pages: int | None = Field(default=None, ge=1, le=10000)
    header: ExtractedHeader
    table_headers: list[str] = Field(max_length=80)
    rows: list[list[str | None]] = Field(max_length=1000)
    printed_row_count: int | None = Field(default=None, ge=0, le=10000)
    warnings: list[str] = Field(default_factory=list)
    _normalize_page_label = model_validator(mode="before")(_split_page_label)

    @model_validator(mode="after")
    def rectangular(self):
        if self.rows and (not self.table_headers or self.doc_type in ("delivery_doc", "unrelated")):
            raise ValueError("Product rows require invoice columns and an invoice page.")
        if any(len(row) != len(self.table_headers) or not any(str(v or "").strip() for v in row)
               for row in self.rows):
            raise ValueError("Each product needs one cell for every column, including nulls.")
        if any(len(title) > 120 for title in self.table_headers):
            raise ValueError("Column label too long.")
        return self


class LayoutDecision(BaseModel):
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    keys: list[str] = Field(min_length=1, max_length=80)
    remember: bool = False
    updated_at: str


class SavedLayoutUpdate(BaseModel):
    keys: list[str] = Field(min_length=1, max_length=80)
