"""
Two-line item rows (SAP proforma invoices, e.g. Hankook / Laufenn).

Each item is printed on two lines; the line parser sees them one at a
time, so they are joined here first:

    010 2020443 | 130 EA | USD | 49.73 | USD | 6,464.90
    195/70R15,08,RA18,L,B,Z,HK

    line no. | material code | quantity unit | currency unit price | currency amount
    size[speed symbol], ply rating, pattern, (3 SAP codes), brand code

    215/65R16V -> size 215/65R16, speed rating V
    195R14C    -> size 195R14C (commercial)
    08         -> P08
    HK / LF    -> HANKOOK / LAUFENN

Order headers, sub totals and totals between the items are not item
lines and are left to the line parser (which ignores them).
"""

from __future__ import annotations

import re

from frappe_pi_validator.extraction.services.table.models import OCRBlock, ParsedRow
from frappe_pi_validator.extraction.services.table.normalizers import (
    normalize_currency,
    normalize_number,
    normalize_pr,
    normalize_unit,
)

ITEM_LINE = re.compile(
    r"""
    ^(?P<line>\d{2,4})\s+
    (?P<code>\d{5,})\s+
    (?P<quantity>\d{1,3}(?:,\d{3})*|\d+)\s*
    (?P<unit>EA|PCS?|SETS?|UNITS?)\s+
    (?P<currency>[A-Z]{3})\s+
    (?P<unit_price>[\d,]+\.\d+)\s+
    [A-Z]{3}\s+
    (?P<amount>[\d,]+\.\d+)$
    """,
    re.IGNORECASE | re.VERBOSE,
)

SPEC_LINE = re.compile(
    r"""
    ^(?P<size>\d[\d./X]*Z?R\d{2}(?:\.5)?C?)
    (?P<speed>[A-Z])?,
    (?P<pr>\d{1,2}),
    (?P<pattern>[^,]+),
    [^,]*,[^,]*,[^,]*,
    (?P<brand>[A-Z]{2,})$
    """,
    re.IGNORECASE | re.VERBOSE,
)

# SAP brand codes; other codes are kept as written.
BRAND_CODES = {
    "HK": "HANKOOK",
    "LF": "LAUFENN",
}


def _line(block: OCRBlock) -> str:
    """Line text without the column separators of the PDF reader."""

    return " ".join(block.text.replace("|", " ").split())


def _row(item: re.Match, spec: re.Match, block: OCRBlock, next_block: OCRBlock) -> ParsedRow:
    quantity = normalize_number(item.group("quantity"))
    pr = int(spec.group("pr"))
    brand = spec.group("brand").upper()

    cells = {
        "item_no": item.group("code"),
        "brand": BRAND_CODES.get(brand, brand),
        "size": spec.group("size").upper(),
        "pattern": spec.group("pattern").strip(),
        "load_speed_rating": (spec.group("speed") or "").upper() or None,
        "pr": normalize_pr(f"{pr}PR") if pr else None,
        "sidewall": None,
        "quantity": int(quantity) if quantity is not None and quantity.is_integer() else quantity,
        "unit": normalize_unit(item.group("unit")),
        "unit_price": normalize_number(item.group("unit_price")),
        "amount": normalize_number(item.group("amount")),
        "currency": normalize_currency(item.group("currency")),
        "qty_in_40hq": None,
    }

    return ParsedRow(
        page=block.page,
        y1=block.y1,
        y2=next_block.y2,
        cells=cells,
        cell_bboxes={},
    )


def parse_two_line_rows(blocks: list[OCRBlock]) -> dict[int, ParsedRow]:
    """
    {index of the item line: row}. The item line and the spec line
    after it are both used; the caller skips them.
    """

    rows: dict[int, ParsedRow] = {}
    index = 0

    while index < len(blocks) - 1:
        block, next_block = blocks[index], blocks[index + 1]

        if block.source != "excel":
            item = ITEM_LINE.match(_line(block))
            spec = item and SPEC_LINE.match(_line(next_block))

            if spec:
                rows[index] = _row(item, spec, block, next_block)
                index += 2
                continue

        index += 1

    return rows
