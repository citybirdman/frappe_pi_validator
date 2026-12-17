"""
Import documents read by Claude (Import Documents page).

One uploaded file may hold several documents (a PDF with the
commercial invoice, packing list, certificate of origin and bill of
lading; an Excel book with the invoice and packing list sheets...), so
the whole file is given to Claude, which finds each document in it,
says what kind it is and where it is (pages / sheets), and returns its
header fields and lines:

    commercial_invoice       seller, buyer, invoice no / date, currency,
                             freight, item lines with prices
    packing_list             item lines with container no, production
                             year, gross weight
    certificate_of_origin    seller, buyer, invoice no
    bill_of_lading           shipper, consignee, B/L no, vessel,
                             containers
    item_reference_mapping   item references: supplier reference ->
                             buyer's item code / name

The file is given to Claude as for the Ready Goods page
(ready_goods_reader.document_content: Excel as text, PDF and images as
they are, so scanned pages are read too); the request goes through
image_reader.request_json, the same engine as the PI Validator.

Pure Python (no frappe import). The API key and model come from the
caller.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

from frappe_pi_validator import image_reader, ready_goods_reader

ReadError = image_reader.ImageReadError

DOCUMENT_TYPES = [
	"commercial_invoice",
	"packing_list",
	"certificate_of_origin",
	"bill_of_lading",
	"item_reference_mapping",
	"other",
]

# Files read at the same time (one Claude request each).
MAX_PARALLEL = 4

PROMPT = """The file above was sent by a tire supplier for one import shipment to the buyer. It may hold one or several documents, of these kinds:

- commercial_invoice: commercial invoice (the seller's invoice for the goods, with prices). A proforma invoice is not one: use "other".
- packing_list: packing list (goods per container / package, weights, no prices or prices as well). A sheet or page titled "CI & PL" that has both prices and container / weight columns is BOTH documents: return it once as commercial_invoice and once as packing_list.
- certificate_of_origin: certificate of origin (often a scanned form).
- bill_of_lading: bill of lading (B/L), including its attached list pages.
- item_reference_mapping: a list of the buyer's items, each with a reference (the supplier's code, the buyer's item code or name).
- other: anything else (bank details sheet, proforma, insurance...).

Classify by the content, never by the file name. Return one entry per document found, in the file's order; a document spread over several pages or sheets is ONE entry, two invoices are two entries.

For each document:
- type: one of the kinds above.
- pages: where it is, e.g. "1-2" for PDF pages, "Sheet: INV" for a sheet, "" for a single image.
- title: the document's own title as written (e.g. "COMMERCIAL INVOICE").
- supplier_name: the seller / exporter / shipper company name as written, "" if none.
- supplier_id: the seller's own registration / tax / VAT / business number as written, "" if none. Never the buyer's numbers.
- buyer_name: the buyer / consignee / notify / sold-to company name as written, "" if none.
- buyer_tax_id: the buyer's tax number as written (TAX ID, VAT No, TRN; some invoices print it as "IMPORT NUMBER" when it is a 15-digit number starting with 3), "" if none. Not the CR number, phone or import licence numbers of other formats.
- invoice_no: the commercial invoice number this document is or refers to ("AS PER INVOICE NO.", "Invoice No."), "" if none. Not the PI / PFI / order / contract number.
- invoice_date: the document date as YYYY-MM-DD, "" if none.
- order_no: the PI / PFI / contract / order number written on it, "" if none.
- currency: ISO code of the amounts (USD, EUR, CNY, SAR...), "" if none.
- bl_no: the bill of lading number. On a bill of lading: its own B/L No. On other documents: the number they give as the B/L number, as written. "" if none.
- vessel: vessel / voyage as written, "" if none.
- freight: on a commercial invoice, the freight amount charged on top of the goods (a "FREIGHT" line), else 0.
- other_charges: on a commercial invoice, other charges added to the goods total (insurance, handling...), else 0. Never deposits or balances.
- total_quantity: the document's total quantity of tires (pieces), 0 if none.
- total_amount: on a commercial invoice, its grand total amount, else 0.
- items: the document's lines (one per tire line; for a packing list one per tire per container). Leave out header, subtotal, total, freight and charge rows. Empty for certificates of origin and bills of lading unless they list tires with quantities.
- references: only for item_reference_mapping: one per item listed, else empty.

Item fields (strings "" and numbers 0 when not given):
- ref: the supplier's code / SAP code / EAN / item no of the tire as written.
- brand, size, pattern, load_index, speed_rating, pr: as written. The size can sit in a description (LH-175/65R14_LS388_82_H -> size 175/65R14, pattern LS388, load_index 82, speed_rating H). load_index keeps dual values (108/106). pr is the ply rating (8PR).
- description: the line's description as written.
- quantity: pieces of the line (PCS, SETS, PACKAGES of single tires).
- unit_price, amount: as written, digits only.
- container_no: the container number the line is loaded in (packing list; 4 letters + 7 digits, e.g. WHSU8665014), "" if none. When the packing list gives the container in a heading above its lines, repeat it on each line.
- seal_no: the container's seal number, "" if none.
- production_year: the tires' production year (e.g. 2026, or the year in a DOT week code like 3826 -> 2026), "" if none.
- gross_weight: kg of the line, 0 if none (a weight given only for the whole container stays 0).

Reference fields: reference (the supplier's code or reference), item_code (the buyer's item code if given, else ""), item_name (the buyer's item name / description if given, else ""), brand, size, pattern (as written, "" if none).

Also return notes: anything the buyer should check (unreadable parts, conflicting numbers), "" if nothing.
"""

TEXT = {"type": "string"}
NUMBER = {"type": "number"}


def _object(properties: dict[str, Any]) -> dict[str, Any]:
	return {
		"type": "object",
		"properties": properties,
		"required": list(properties),
		"additionalProperties": False,
	}


ITEM = _object(
	{
		"ref": TEXT,
		"brand": TEXT,
		"size": TEXT,
		"pattern": TEXT,
		"load_index": TEXT,
		"speed_rating": TEXT,
		"pr": TEXT,
		"description": TEXT,
		"quantity": NUMBER,
		"unit_price": NUMBER,
		"amount": NUMBER,
		"container_no": TEXT,
		"seal_no": TEXT,
		"production_year": TEXT,
		"gross_weight": NUMBER,
	}
)

REFERENCE = _object(
	{
		"reference": TEXT,
		"item_code": TEXT,
		"item_name": TEXT,
		"brand": TEXT,
		"size": TEXT,
		"pattern": TEXT,
	}
)

DOCUMENT = _object(
	{
		"type": {"type": "string", "enum": DOCUMENT_TYPES},
		"pages": TEXT,
		"title": TEXT,
		"supplier_name": TEXT,
		"supplier_id": TEXT,
		"buyer_name": TEXT,
		"buyer_tax_id": TEXT,
		"invoice_no": TEXT,
		"invoice_date": TEXT,
		"order_no": TEXT,
		"currency": TEXT,
		"bl_no": TEXT,
		"vessel": TEXT,
		"freight": NUMBER,
		"other_charges": NUMBER,
		"total_quantity": NUMBER,
		"total_amount": NUMBER,
		"items": {"type": "array", "items": ITEM},
		"references": {"type": "array", "items": REFERENCE},
	}
)

SCHEMA = _object({"documents": {"type": "array", "items": DOCUMENT}, "notes": TEXT})


def _text(value: Any) -> str:
	return " ".join(str(value or "").split())


def _number(value: Any) -> float:
	try:
		return float(value or 0)
	except (TypeError, ValueError):
		return 0.0


def _clean_document(document: dict[str, Any]) -> dict[str, Any]:
	clean = {key: _text(value) for key, value in document.items() if key not in ("items", "references")}

	for key in ("freight", "other_charges", "total_quantity", "total_amount"):
		clean[key] = _number(document.get(key))

	clean["currency"] = clean.get("currency", "").upper()
	clean["items"] = [
		{
			key: _number(value) if key in ("quantity", "unit_price", "amount", "gross_weight") else _text(value)
			for key, value in item.items()
		}
		for item in document.get("items") or []
	]
	clean["references"] = [
		{key: _text(value) for key, value in reference.items()} for reference in document.get("references") or []
	]

	return clean


def read_file(file_path: str, file_name: str, api_key: str | None = None, model: str | None = None) -> dict:
	"""{"file_name", "documents": [...], "notes"} of one file."""

	answer = image_reader.request_json(
		ready_goods_reader.document_content(file_path, file_name) + [{"type": "text", "text": PROMPT}],
		SCHEMA,
		api_key=api_key,
		model=model,
		subject="file",
	)

	return {
		"file_name": file_name,
		"documents": [_clean_document(document) for document in answer.get("documents") or []],
		"notes": _text(answer.get("notes")),
	}


def read_files(files: list[dict], api_key: str | None = None, model: str | None = None) -> list[dict]:
	"""
	files: [{"path", "file_name", "file_url"}]. Read at the same time;
	a file that fails is returned with its error (the others are kept).
	"""

	def read(file: dict) -> dict:
		try:
			result = read_file(file["path"], file["file_name"], api_key=api_key, model=model)
		except ReadError as error:
			result = {"file_name": file["file_name"], "documents": [], "notes": "", "error": str(error)}

		result["file_url"] = file.get("file_url")
		return result

	with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, len(files) or 1)) as pool:
		return list(pool.map(read, files))
