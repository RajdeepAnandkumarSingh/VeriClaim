import asyncio
import json
import re
from datetime import datetime
from io import BytesIO

import pdfplumber
import pymupdf
from google import genai
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings, get_settings
from app.schemas.extraction import (
    InvoiceExtraction,
    InvoiceLineItem,
    PolicyClauseHit,
    PolicyDocumentExtraction,
)
from app.security.pii_redactor import PiiRedactor, restore_pii

_PHONE_PATTERN = re.compile(
    r"(?:Phone|Tel|Mobile|Contact|Ph)\s*[:#-]?\s*(\+?\d[\d\s\-().]{7,}\d)",
    re.IGNORECASE,
)
_TAX_ID_PATTERN = re.compile(
    r"(?:GSTIN|GST\s*ID|GST|TIN|EIN|VAT|TAX\s*ID)\s*[:#-]?\s*([A-Z0-9-]{6,20})",
    re.IGNORECASE,
)
_DATE_LABELED_PATTERN = re.compile(
    r"(?:Invoice\s*Date|Date\s*of\s*Issue|Bill\s*Date|Date)\s*[:#-]?\s*([0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{1,2}[/-][0-9]{1,2}[/-][0-9]{2,4})",
    re.IGNORECASE,
)
_GRAND_TOTAL_PATTERN = re.compile(
    r"(?:Grand\s*Total|Total\s*Amount|Net\s*Payable|Amount\s*Due|Invoice\s*Total)\s*[:#-]?\s*[$₹€£]?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)
_VENDOR_LABELED_PATTERN = re.compile(
    r"(?:Vendor|Garage|Repair\s*Shop|Hospital|Clinic|Provider|Billed\s*By)\s*[:#-]\s*(.+)",
    re.IGNORECASE,
)
_INVOICE_NUMBER_PATTERN = re.compile(
    r"(?:Invoice|Bill|Receipt)\s*(?:No\.?|Number|#)\s*[:#-]?\s*([A-Z0-9][A-Z0-9\-/]{2,31})",
    re.IGNORECASE,
)
_POLICY_NUMBER_PATTERN = re.compile(
    r"(?:Policy\s*(?:No|Number|#))\s*[:#-]?\s*([A-Z0-9-]{4,32})",
    re.IGNORECASE,
)
_COVERAGE_LIMIT_PATTERN = re.compile(
    r"(?:limit|maximum|cap|up\s*to)\s*(?:of|:)?\s*[$₹€£]?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)


class _LlmInvoicePayload(BaseModel):
    """Subset schema requested from Gemini structured JSON invoice extraction."""

    model_config = ConfigDict(frozen=True)

    vendor_name: str | None = None
    vendor_phone: str | None = None
    vendor_gst_or_tax_id: str | None = None
    invoice_date: str | None = None
    line_items: list[InvoiceLineItem] = Field(default_factory=list)
    grand_total: float = Field(ge=0.0, default=0.0)


def _parse_currency(raw: str | None) -> float | None:
    """Convert a formatted currency cell string into a float."""
    if not raw:
        return None
    cleaned = re.sub(r"[^\d.]", "", raw.replace(",", ""))
    if not cleaned:
        return None
    try:
        return round(float(cleaned), 2)
    except ValueError:
        return None


def _normalize_date(raw: str | None) -> str | None:
    """Normalize common invoice date strings to ISO YYYY-MM-DD when possible."""
    if not raw:
        return None
    candidate = raw.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(candidate, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return candidate


def _extract_pdf_text_and_tables_sync(
    pdf_bytes: bytes,
) -> tuple[str, int, list[list[list[str | None]]]]:
    """Extract raw text via PyMuPDF and structured tables via pdfplumber."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        page_count = len(doc)
        pages_text = [page.get_text("text") for page in doc]
    raw_text = "\n".join(pages_text).strip()

    tables: list[list[list[str | None]]] = []
    with pdfplumber.open(BytesIO(pdf_bytes)) as plumber_pdf:
        for page in plumber_pdf.pages:
            page_tables = page.extract_tables() or []
            tables.extend(page_tables)

    return raw_text, page_count, tables


def _extract_line_items_from_tables(
    tables: list[list[list[str | None]]],
) -> list[InvoiceLineItem]:
    """Parse structured table rows extracted by pdfplumber into InvoiceLineItem entries."""
    items: list[InvoiceLineItem] = []
    for table in tables:
        if not table or len(table) < 2:
            continue

        header_idx: int | None = None
        col_map: dict[str, int] = {}
        for idx, row in enumerate(table):
            normalized = [(cell or "").strip().lower() for cell in row]
            if any("desc" in c or "item" in c or "part" in c or "service" in c for c in normalized):
                header_idx = idx
                for col_i, col_name in enumerate(normalized):
                    if any(k in col_name for k in ("desc", "item", "part", "service")):
                        col_map.setdefault("description", col_i)
                    elif any(k in col_name for k in ("qty", "quantity", "units")):
                        col_map.setdefault("quantity", col_i)
                    elif any(k in col_name for k in ("unit", "rate", "price")):
                        col_map.setdefault("unit_price", col_i)
                    elif any(k in col_name for k in ("total", "amount")):
                        col_map.setdefault("total", col_i)
                break

        if header_idx is None or "description" not in col_map:
            continue

        for row in table[header_idx + 1 :]:
            cells = [(cell or "").strip() for cell in row]
            if not any(cells):
                continue
            desc = cells[col_map["description"]] if col_map["description"] < len(cells) else ""
            lower_desc = desc.lower()
            if not desc or any(
                skip in lower_desc for skip in ("grand total", "subtotal", "tax", "total amount")
            ):
                continue

            qty_val = (
                _parse_currency(cells[col_map["quantity"]])
                if "quantity" in col_map and col_map["quantity"] < len(cells)
                else None
            )
            unit_val = (
                _parse_currency(cells[col_map["unit_price"]])
                if "unit_price" in col_map and col_map["unit_price"] < len(cells)
                else None
            )
            total_val = (
                _parse_currency(cells[col_map["total"]])
                if "total" in col_map and col_map["total"] < len(cells)
                else None
            )

            quantity = qty_val if qty_val is not None else 1.0
            if unit_val is None and total_val is not None and quantity > 0:
                unit_val = round(total_val / quantity, 2)
            if total_val is None and unit_val is not None:
                total_val = round(quantity * unit_val, 2)
            if unit_val is None or total_val is None:
                continue

            items.append(
                InvoiceLineItem(
                    description=desc,
                    quantity=quantity,
                    unit_price=unit_val,
                    total=total_val,
                )
            )
    return items


def _extract_line_items_from_text(raw_text: str) -> list[InvoiceLineItem]:
    """Fallback regex parser for plain-text invoices without detected PDF borders."""
    line_pattern = re.compile(
        r"^(?P<desc>[A-Za-z][A-Za-z0-9\s\-/&(),]{2,60}?)\s+"
        r"(?P<qty>\d+(?:\.\d+)?)\s+"
        r"[$₹€£]?(?P<unit>\d[\d,]*(?:\.\d{1,2})?)\s+"
        r"[$₹€£]?(?P<total>\d[\d,]*(?:\.\d{1,2})?)$"
    )
    items: list[InvoiceLineItem] = []
    for line in raw_text.splitlines():
        match = line_pattern.match(line.strip())
        if not match:
            continue
        desc = match.group("desc").strip()
        if any(stop in desc.lower() for stop in ("grand total", "subtotal", "invoice")):
            continue
        qty = float(match.group("qty"))
        unit_price = _parse_currency(match.group("unit")) or 0.0
        total = _parse_currency(match.group("total")) or round(qty * unit_price, 2)
        items.append(
            InvoiceLineItem(
                description=desc,
                quantity=qty,
                unit_price=unit_price,
                total=total,
            )
        )
    return items


def _parse_invoice_locally(
    raw_text: str,
    tables: list[list[list[str | None]]],
) -> InvoiceExtraction:
    """Deterministically parse invoice fields from extracted PDF text and tables."""
    vendor_name: str | None = None
    vendor_match = _VENDOR_LABELED_PATTERN.search(raw_text)
    if vendor_match:
        vendor_name = vendor_match.group(1).strip()
    else:
        for line in raw_text.splitlines():
            stripped = line.strip()
            if stripped and not any(
                prefix in stripped.lower()
                for prefix in ("invoice", "tax id", "gstin", "phone", "date", "bill to")
            ):
                vendor_name = stripped
                break

    phone_match = _PHONE_PATTERN.search(raw_text)
    vendor_phone = phone_match.group(1).strip() if phone_match else None

    tax_match = _TAX_ID_PATTERN.search(raw_text)
    vendor_gst_or_tax_id = tax_match.group(1).strip() if tax_match else None

    date_match = _DATE_LABELED_PATTERN.search(raw_text)
    invoice_date = _normalize_date(date_match.group(1)) if date_match else None

    inv_num_match = _INVOICE_NUMBER_PATTERN.search(raw_text)
    invoice_number = inv_num_match.group(1).strip() if inv_num_match else None

    line_items = _extract_line_items_from_tables(tables)
    if not line_items:
        line_items = _extract_line_items_from_text(raw_text)

    grand_total_match = _GRAND_TOTAL_PATTERN.search(raw_text)
    if grand_total_match:
        grand_total = _parse_currency(grand_total_match.group(1)) or 0.0
    else:
        grand_total = round(sum(item.total for item in line_items), 2)

    return InvoiceExtraction(
        vendor_name=vendor_name,
        vendor_phone=vendor_phone,
        vendor_gst_or_tax_id=vendor_gst_or_tax_id,
        invoice_number=invoice_number,
        invoice_date=invoice_date,
        line_items=line_items,
        grand_total=grand_total,
        raw_text=raw_text,
        extraction_source="local_parser",
    )


def _parse_policy_locally(raw_text: str, page_count: int) -> PolicyDocumentExtraction:
    """Parse POLICY_PDF text into structured PolicyClauseHit clauses."""
    policy_match = _POLICY_NUMBER_PATTERN.search(raw_text)
    policy_number = policy_match.group(1).strip() if policy_match else None

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", raw_text) if p.strip()]
    if len(paragraphs) <= 1:
        paragraphs = [line.strip() for line in raw_text.splitlines() if line.strip()]

    clauses: list[PolicyClauseHit] = []
    for index, block in enumerate(paragraphs, start=1):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        section_title = lines[0][:120] if lines else f"Clause {index}"
        lower_block = block.lower()
        is_exclusion = any(
            kw in lower_block for kw in ("exclusion", "not covered", "excluded", "void")
        )
        limit_match = _COVERAGE_LIMIT_PATTERN.search(block)
        coverage_limit = _parse_currency(limit_match.group(1)) if limit_match else None

        clauses.append(
            PolicyClauseHit(
                clause_id=f"clause-{index:03d}",
                section_title=section_title,
                clause_text=block,
                coverage_limit=coverage_limit,
                relevance_score=1.0,
                is_exclusion=is_exclusion,
            )
        )

    return PolicyDocumentExtraction(
        policy_number=policy_number,
        page_count=page_count,
        raw_text=raw_text,
        clauses=clauses,
    )


class DocumentExtractor:
    """PDF document parser for INVOICE_BILL and POLICY_PDF artifacts."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    async def extract_invoice(
        self,
        pdf_bytes: bytes,
        *,
        force_mock: bool = False,
    ) -> InvoiceExtraction:
        """Parse INVOICE_BILL PDF bytes via PyMuPDF + pdfplumber and LLM or local parser."""
        raw_text, _page_count, tables = await asyncio.to_thread(
            _extract_pdf_text_and_tables_sync,
            pdf_bytes,
        )

        if force_mock or not self._settings.gemini_api_key.strip():
            return _parse_invoice_locally(raw_text, tables)

        redactor = PiiRedactor()
        masked_raw_text = redactor.redact_text(raw_text)
        masked_tables = [
            [
                [redactor.redact_text(cell) if cell is not None else None for cell in row]
                for row in table
            ]
            for table in tables
        ]

        client = genai.Client(api_key=self._settings.gemini_api_key)
        prompt = (
            "Extract structured invoice metadata and every line item from the following "
            "PDF text and pdfplumber table rows. Normalize invoice_date to YYYY-MM-DD.\n\n"
            f"RAW_TEXT:\n{masked_raw_text}\n\n"
            f"EXTRACTED_TABLES_JSON:\n{json.dumps(masked_tables)}"
        )
        response = await client.aio.models.generate_content(
            model=self._settings.gemini_text_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=_LlmInvoicePayload,
                temperature=0.0,
            ),
        )
        if not response.text:
            raise ValueError("Gemini LLM returned an empty invoice extraction response.")

        payload = _LlmInvoicePayload.model_validate_json(response.text)
        pmap = redactor.placeholder_map
        inv_num_match = _INVOICE_NUMBER_PATTERN.search(raw_text)
        restored_line_items = [
            InvoiceLineItem(
                description=restore_pii(item.description, pmap),
                quantity=item.quantity,
                unit_price=item.unit_price,
                total=item.total,
            )
            for item in payload.line_items
        ]
        return InvoiceExtraction(
            vendor_name=restore_pii(payload.vendor_name, pmap) if payload.vendor_name else None,
            vendor_phone=restore_pii(payload.vendor_phone, pmap) if payload.vendor_phone else None,
            vendor_gst_or_tax_id=(
                restore_pii(payload.vendor_gst_or_tax_id, pmap)
                if payload.vendor_gst_or_tax_id
                else None
            ),
            invoice_number=inv_num_match.group(1).strip() if inv_num_match else None,
            invoice_date=_normalize_date(payload.invoice_date),
            line_items=restored_line_items,
            grand_total=payload.grand_total,
            raw_text=raw_text,
            extraction_source="gemini_llm",
        )

    async def extract_policy(self, pdf_bytes: bytes) -> PolicyDocumentExtraction:
        """Parse POLICY_PDF bytes into structured clauses via PyMuPDF + pdfplumber."""
        raw_text, page_count, _tables = await asyncio.to_thread(
            _extract_pdf_text_and_tables_sync,
            pdf_bytes,
        )
        return _parse_policy_locally(raw_text, page_count)
