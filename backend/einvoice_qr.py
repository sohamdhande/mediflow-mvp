"""Local e-invoice QR evidence. Decoding alone never authenticates a document."""
from __future__ import annotations

import base64
import binascii
import json
import re
from decimal import Decimal, InvalidOperation

from PIL import Image, ImageOps

from backend.critical_fields import parse_date_preserve_raw, validate_gstin_checksum


def parse_payload(raw: bytes) -> dict | None:
    if not 10 < len(raw) <= 8192 or not re.fullmatch(rb"[\w-]+\.[\w-]+\.[\w-]+", raw):
        return None
    try:
        payload = raw.split(b".")[1]
        obj = json.loads(base64.urlsafe_b64decode(payload + b"=" * (-len(payload) % 4)), parse_float=Decimal)
        data = obj.get("data") if isinstance(obj, dict) else None
        if isinstance(data, str):
            data = json.loads(data, parse_float=Decimal)
        if not isinstance(data, dict) or data.get("DocTyp", "INV") != "INV":
            return None
        def field(name):
            return str(data.get(name) or "").strip()
        if not validate_gstin_checksum(field("SellerGstin"))[0] or not re.fullmatch(r"[\w/-]{1,64}", field("DocNo")):
            return None
        if not re.fullmatch(r"[0-9a-fA-F]{64}", field("Irn")):
            return None
        result = dict(signature_verified=False, supplier_gstin=field("SellerGstin"),
                      invoice_number=field("DocNo"), irn=field("Irn"))
        if validate_gstin_checksum(field("BuyerGstin"))[0]:
            result["buyer_gstin"] = field("BuyerGstin")
        if parse_date_preserve_raw(field("DocDt"))["normalized"]:
            result["invoice_date"] = field("DocDt")
        if re.fullmatch(r"\d{1,6}", field("ItemCnt")):
            result["item_count"] = int(field("ItemCnt"))
        if re.fullmatch(r"\d{2,8}", field("MainHsnCode")):
            result["main_hsn_code"] = field("MainHsnCode")
        amount = Decimal(str(data.get("TotInvVal", "0")))
        if amount.is_finite() and 0 < amount < Decimal("1e15"):
            result["invoice_total"] = str(amount)
        return result
    except (ValueError, binascii.Error, InvalidOperation, RecursionError, TypeError):
        return None


def _read_codes(image, reader):
    """Retry only small detected QR regions. Never consume undecodable payload bytes."""
    fmt = reader.BarcodeFormat.QRCode
    codes = reader.read_barcodes(image, formats=fmt, return_errors=True)
    retries = 0
    for code in codes:
        if code.valid:
            yield code.bytes
            continue
        if retries >= 3:
            continue
        pos = code.position
        corners = (pos.top_left, pos.top_right, pos.bottom_left, pos.bottom_right)
        xs, ys = [p.x for p in corners], [p.y for p in corners]
        w, h = max(xs) - min(xs), max(ys) - min(ys)
        if not (60 <= min(w, h) and max(w, h) <= 600 and .7 <= w/h <= 1.4):
            continue
        retries += 1
        region = image.crop((min(xs)-12, min(ys)-12, max(xs)+12, max(ys)+12))
        zoom = region.resize((2*region.width, 2*region.height), Image.Resampling.BICUBIC)
        for found in reader.read_barcodes(zoom, formats=fmt):
            if found.valid:
                yield found.bytes


def decode_einvoice_qr(*paths):
    try:
        import zxingcpp
    except (ImportError, OSError):
        return None
    for path in dict.fromkeys(paths):
        if not path:
            continue
        try:
            with Image.open(path) as original:
                original.thumbnail((3000, 3000))
                gray = original.convert("L")
            for image in (gray, ImageOps.autocontrast(gray)):
                results = {r["irn"]: r for raw in _read_codes(image, zxingcpp) if (r := parse_payload(raw))}
                if results:
                    return next(iter(results.values())) if len(results) == 1 else None
        except (OSError, ValueError, RuntimeError, TypeError, Image.DecompressionBombError):
            continue
    return None


def discrepancies(header, pages, items, complete):
    """Compare once per invoice. A repeated code on every page is not a per-page count."""
    from backend.validation import to_decimal
    seen = set()
    for page in pages:
        qr = (page.get("identity") or {}).get("einvoice_qr")
        if not qr or page.get("is_duplicate_of") or page.get("role") != "invoice_page":
            continue
        for key in ("supplier_gstin", "buyer_gstin", "invoice_number", "invoice_date", "invoice_total"):
            value, printed = header.get(key), qr.get(key)
            if not value or not printed or (key, printed) in seen:
                continue
            seen.add((key, printed))
            if key == "invoice_total":
                if not complete:
                    continue
                amount = to_decimal(value)
                delta = to_decimal(header.get("round_off")) or Decimal(0)
                # IRP TotInvVal is the final rounded invoice value; scan may hold pre-round sum.
                matches = amount in (to_decimal(printed), to_decimal(printed) - delta)
            elif (key == "invoice_number" and header.get("irn")
                  and header["irn"].lower() == qr["irn"].lower()
                  and header.get("supplier_gstin") == qr["supplier_gstin"]):
                # The QR may omit padding on the first numeric segment. Keep the
                # printed identifier intact for duplicate checks and exports.
                def unpad(number):
                    return re.sub(r"^0+(?=\d+(?:[/-]|$))", "", number.strip().upper())
                matches = unpad(value) == unpad(printed)
            elif key == "invoice_date":
                matches = parse_date_preserve_raw(value)["normalized"] == parse_date_preserve_raw(printed)["normalized"]
            else:
                matches = value.strip().upper() == printed.upper()
            if not matches:
                yield key, f"Check {key.replace('_', ' ')} against the photo. The unverified QR reads {printed}, the scan reads {value}."
        count = qr.get("item_count")
        if complete and count is not None and count != len(items) and ("count", count) not in seen:
            seen.add(("count", count))
            yield None, f"The QR lists {count} items. Check the {len(items)} extracted rows against the invoice."
