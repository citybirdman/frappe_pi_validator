from __future__ import annotations

from frappe_pi_validator.extraction.services.table.brands import fill_truncated_brands
from frappe_pi_validator.extraction.services.table.models import OCRBlock, ParsedRow
from frappe_pi_validator.extraction.services.table.parsers import TireRowParser
from frappe_pi_validator.extraction.services.table.two_line import parse_two_line_rows


class TableService:
    """
    High-level table extraction service.

    Detection and parsing logic live inside app.services.table.
    This class only coordinates the extraction flow.
    """

    def __init__(self):
        self.row_parser = TireRowParser()

    def parse_rows(
        self,
        blocks: list[OCRBlock],
    ) -> list[ParsedRow]:

        rows: list[ParsedRow] = []

        # Items printed on two lines (SAP invoices) are joined first;
        # both lines are then skipped by the line parser.
        two_line_rows = parse_two_line_rows(blocks)
        skipped = set(two_line_rows) | {index + 1 for index in two_line_rows}

        for index, block in enumerate(blocks):
            if index in two_line_rows:
                rows.append(two_line_rows[index])
                continue

            if index in skipped:
                continue

            parsed = self.row_parser.parse(block)

            if parsed is None:
                continue

            rows.append(parsed)

        rows = self._deduplicate_rows(rows)

        fill_truncated_brands([row.cells for row in rows])

        return rows

    @staticmethod
    def _deduplicate_rows(
        rows: list[ParsedRow],
    ) -> list[ParsedRow]:

        result: list[ParsedRow] = []
        seen: set[tuple] = set()

        for row in rows:
            cells = row.cells

            key = (
                row.page,
                cells.get("item_no"),
                cells.get("size"),
                cells.get("quantity"),
                cells.get("amount"),
            )

            if key in seen:
                continue

            seen.add(key)
            result.append(row)

        return result
