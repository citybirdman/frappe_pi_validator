"""
Ready goods documents read by Claude.

Suppliers send their open orders in many layouts (back order lists,
shipment plans, production plans, order details...), so the whole
document is given to Claude, which returns one row per tire (per order
when the document splits it) with the quantity the supplier still has
to ship. These rows are then matched to Item codes and compared with
the supplier's pending Purchase Orders (ready_goods.py).

Input to Claude:

    .xlsx / .xlsm / .xls   every sheet as text, row by row (and large
                           pictures pasted in an .xlsx)
    .pdf                   the PDF itself
    images                 the image

Pure Python (no frappe import). The API key and model come from the
caller, as for image_reader.
"""

from __future__ import annotations

import base64
import datetime
import os
from typing import Any

from frappe_pi_validator import image_reader
from frappe_pi_validator.extraction.services.table.brands import canonical_brand
from frappe_pi_validator.extraction.services.table.normalizers import format_size, normalize_pr

EXCEL_EXTENSIONS = {".xlsx", ".xlsm", ".xls"}

# Claude's context holds far more, but a sheet this large is not a
# ready goods list; refuse rather than cut it.
MAX_TEXT_CHARS = 600_000
MAX_PDF_BYTES = 30 * 1024 * 1024

PROMPT = """The document above comes from a tire supplier: a list of the buyer's open orders (back order list, shipment plan, production plan, order details, ready goods list...). The buyer will compare it with its own pending purchase orders (ordered minus already invoiced), so it needs, per tire, the quantity the supplier STILL HAS TO SHIP.

Return one item per tire line of the document. When the document splits one tire's quantity over several orders (columns or rows per SO / PO / contract / PI), return one item per tire per order, with order_no set.

For each item:
- order_no: the supplier's order / SO / PO / contract / PI number of the quantity, "" if none.
- buyer: the customer the line belongs to when the document has several (e.g. one sheet or section per customer), else "".
- item_no: the supplier's code / SAP code / EAN / SKU of the tire, "" if none.
- brand, size, pattern, load_index, speed_rating, pr: as written in the document. The size can be split over columns (width 275, series 70, rim 16 -> 275/70R16) or inside a code or description (LH-175/65R14_LS388_82_H_TG1D -> size 175/65R14, pattern LS388, load_index 82, speed_rating H). load_index keeps dual values (108/106). pr is the ply rating (8PR), "" if none. brand "" if not written.
- description: the line's description as written, "" if none.
- quantity: the number of tires of this line still to be shipped to the buyer. Use the column that means open / pending / balance / back order / remaining / not yet shipped. In a production plan, add the produced (ready) quantity and the carry over (still to produce) of the order. In a shipment plan with PI balances, use the balance of the PI / order. Never use: the original order quantity when a remaining quantity is given, quantities already shipped or loaded, container capacity (PCS / 40HQ), CBM, fill rate, prices, or a total column next to per-order columns (it would count twice).
- quantity_column: the column header(s) the quantity was taken from, as written (e.g. "PENDING ORDER QTY." or "Prod + Carry over (SO 3001859613)").

Leave out header, total and subtotal rows, and lines whose quantity still to ship is 0 or empty. Text in a quantity cell (e.g. "ask for production") is not a quantity: leave the line out.

Also return:
- supplier: the supplier / seller name if written in the document, else "".
- document_kind: a few words on what the document is (e.g. "back order list").
- quantity_basis: one sentence on which quantity you used and why.
- notes: anything the buyer should check (ambiguous columns, lines skipped and why), "" if nothing.
"""

TEXT = {"type": "string"}

SCHEMA = {
	"type": "object",
	"properties": {
		"supplier": TEXT,
		"document_kind": TEXT,
		"quantity_basis": TEXT,
		"notes": TEXT,
		"items": {
			"type": "array",
			"items": {
				"type": "object",
				"properties": {
					"order_no": TEXT,
					"buyer": TEXT,
					"item_no": TEXT,
					"brand": TEXT,
					"size": TEXT,
					"pattern": TEXT,
					"load_index": TEXT,
					"speed_rating": TEXT,
					"pr": TEXT,
					"description": TEXT,
					"quantity": {"type": "number"},
					"quantity_column": TEXT,
				},
				"required": [
					"order_no",
					"buyer",
					"item_no",
					"brand",
					"size",
					"pattern",
					"load_index",
					"speed_rating",
					"pr",
					"description",
					"quantity",
					"quantity_column",
				],
				"additionalProperties": False,
			},
		},
	},
	"required": ["supplier", "document_kind", "quantity_basis", "notes", "items"],
	"additionalProperties": False,
}

ReadError = image_reader.ImageReadError


# Excel as text


def _cell_text(value: Any) -> str:
	if value is None:
		return ""

	if isinstance(value, datetime.datetime):
		return value.strftime("%Y-%m-%d") if value.time() == datetime.time() else value.isoformat(" ")

	if isinstance(value, datetime.date):
		return value.isoformat()

	if isinstance(value, float):
		return str(int(value)) if value.is_integer() else f"{value:.6g}"

	return " ".join(str(value).split()).replace("|", "/")


def _sheet_text(title: str, rows) -> str:
	"""
	"## Sheet: title" then one line per non-empty row: its Excel row
	number and the cells joined by " | " (empty cells kept, so columns
	stay aligned).
	"""

	lines = [f"## Sheet: {title}"]

	for number, row in enumerate(rows, start=1):
		cells = [_cell_text(value) for value in row]

		while cells and not cells[-1]:
			cells.pop()

		if cells:
			lines.append(f"R{number}: " + " | ".join(cells))

	return "\n".join(lines)


def _xlsx_text(file_path: str) -> str:
	from openpyxl import load_workbook

	workbook = load_workbook(file_path, read_only=True, data_only=True)

	try:
		return "\n\n".join(
			_sheet_text(sheet.title, sheet.iter_rows(values_only=True))
			for sheet in workbook.worksheets
			if sheet.sheet_state == "visible"
		)
	finally:
		workbook.close()


def _xls_text(file_path: str) -> str:
	import xlrd

	book = xlrd.open_workbook(file_path)
	parts = []

	for sheet in book.sheets():
		if sheet.visibility:
			continue

		def value(cell):
			if cell.ctype == xlrd.XL_CELL_DATE:
				try:
					return xlrd.xldate.xldate_as_datetime(cell.value, book.datemode)
				except Exception:
					return cell.value
			return cell.value

		parts.append(_sheet_text(sheet.name, ([value(c) for c in sheet.row(r)] for r in range(sheet.nrows))))

	return "\n\n".join(parts)


def excel_text(file_path: str, file_name: str) -> str:
	if os.path.splitext(file_name)[1].lower() == ".xls":
		return _xls_text(file_path)

	return _xlsx_text(file_path)


# Claude


def document_content(file_path: str, file_name: str) -> list[dict[str, Any]]:
	"""Content blocks giving Claude the whole document."""

	extension = os.path.splitext(file_name)[1].lower()

	if extension in EXCEL_EXTENSIONS:
		text = excel_text(file_path, file_name)

		if len(text) > MAX_TEXT_CHARS:
			raise ReadError("The file is too large to read in one go. Send the open orders sheet only.")

		content = [{"type": "text", "text": f"Spreadsheet {file_name}:\n\n{text}"}]

		if extension != ".xls":
			pictures = image_reader.xlsx_pictures(file_path)[: image_reader.MAX_IMAGES]
			content += [image_reader._image_block(picture) for picture in pictures]

		return content

	if extension == ".pdf":
		if os.path.getsize(file_path) > MAX_PDF_BYTES:
			raise ReadError("The PDF is too large to read.")

		with open(file_path, "rb") as pdf:
			data = base64.standard_b64encode(pdf.read()).decode("utf-8")

		return [
			{
				"type": "document",
				"source": {"type": "base64", "media_type": "application/pdf", "data": data},
				"title": file_name,
			}
		]

	if image_reader.is_image(file_name):
		return [image_reader._image_block(image_reader.open_image(file_path))]

	raise ReadError("Only PDF, Excel and image files are supported.")


def _text(value: Any) -> str | None:
	text = " ".join(str(value or "").split())
	return text or None


def _item(row: dict[str, Any]) -> dict[str, Any]:
	"""Claude's row in the item fields of the PI Validator."""

	load_index = _text(row.get("load_index"))
	speed_rating = _text(row.get("speed_rating"))
	order_no = _text(row.get("order_no"))
	buyer = _text(row.get("buyer"))

	return {
		"source": " / ".join(part for part in (buyer, order_no) if part) or None,
		"order_no": order_no,
		"buyer": buyer,
		"item_no": _text(row.get("item_no")),
		"brand": canonical_brand(_text(row.get("brand"))),
		"brand_as_written": _text(row.get("brand")),
		"size": format_size(_text(row.get("size"))),
		"pattern": _text(row.get("pattern")),
		"load_index": load_index.upper() if load_index else None,
		"speed_rating": speed_rating.upper() if speed_rating else None,
		"load_speed_rating": f"{load_index or ''}{speed_rating or ''}".upper() or None,
		"pr": normalize_pr(_text(row.get("pr"))),
		"description": _text(row.get("description")),
		"quantity": float(row.get("quantity") or 0),
		"quantity_column": _text(row.get("quantity_column")),
		"extraction_method": "claude",
	}


def read_document(
	file_path: str, file_name: str, api_key: str | None = None, model: str | None = None
) -> dict[str, Any]:
	"""
	items (PI Validator item fields + order_no, buyer, quantity_column),
	raw_tables (none), summary, and Claude's supplier / notes.
	"""

	answer = image_reader.request_json(
		document_content(file_path, file_name) + [{"type": "text", "text": PROMPT}],
		SCHEMA,
		api_key=api_key,
		model=model,
		subject="file",
	)

	items = [_item(row) for row in answer.get("items") or [] if float(row.get("quantity") or 0) > 0]

	warnings = [answer["notes"]] if _text(answer.get("notes")) else []

	if not items:
		warnings.append("No open quantities found in this file.")

	return {
		"items": items,
		"raw_tables": [],
		"supplier_name": _text(answer.get("supplier")),
		"summary": {
			"document_type": _text(answer.get("document_kind")) or os.path.splitext(file_name)[1].lstrip("."),
			"item_count": len(items),
			"total_quantity": sum(item["quantity"] for item in items),
			"quantity_basis": _text(answer.get("quantity_basis")),
			"engine": f"claude ({model or image_reader.DEFAULT_MODEL})",
			"warnings": warnings,
		},
	}
