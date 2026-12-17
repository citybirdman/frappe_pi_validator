# Copyright (c) 2026, Ahmed Zaytoon and contributors
# For license information, please see license.txt

"""
Import Documents page (/app/import-documents).

The user uploads the shipment's files (commercial invoice, packing
list, certificate of origin, bill of lading, item reference mapping,
in any grouping); Claude finds and reads each document
(import_reader), then this module:

    - matches the supplier and the items,
    - validates supplier / company names and numbers across the
      documents and against ERPNext (Supplier, Company Tax ID),
    - plans the Purchase Invoice lines over the supplier's open
      Purchase Order rows, oldest first (FIFO, sql/ppoi.sql as given),
    - creates the draft Purchase Invoice, then the draft Packing List.

Methods (login, page roles):

    POST read_documents          file_urls=[...]          -> {"job_id"}
    GET  read_result             job_id                   -> {"status", "files"}
    POST evaluate                files, edits, company    -> page data
    POST create_purchase_invoice files, edits, company    -> PI name
    POST create_packing_list     files, edits, company, purchase_invoice -> name

files is what read_result returned; edits holds the user's changes:

    {"supplier", "title", "production_year" (default year),
     "ci": {"<row>": {"item_code"}},
     "pl": {"<row>": {"item_code", "production_year", "cntr_no"}}}

Nothing is submitted.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate

from frappe_pi_validator import image_reader, import_reader, invoice_info, item_matching
from frappe_pi_validator.api import (
	check_page_access,
	claude_settings,
	get_file_path,
	use_site_brands,
)
from frappe_pi_validator.extraction.services.table.brands import (
	base_name,
	canonical_brand,
)
from frappe_pi_validator.extraction.services.table.normalizers import (
	format_size,
	normalize_pr,
)

PAGE = "import-documents"

CACHE = "pi_validator:import_documents:{}"
READ_TIMEOUT = 20 * 60

CI = "commercial_invoice"
PL = "packing_list"
CO = "certificate_of_origin"
BL = "bill_of_lading"
MAPPING = "item_reference_mapping"

DOCUMENT_COLUMNS = [CI, PL, CO, BL]

GREEN = "green"
RED = "red"
YELLOW = "yellow"

CONTAINER_NO_LENGTH = 11

PACKING_LIST = "Packing List"

_fifo_query = None


# Reading (background job, as the Ready Goods page)


@frappe.whitelist(methods=["POST"])
def read_documents(file_urls) -> dict:
	"""Start reading the uploaded files with Claude; poll read_result(job_id)."""

	check_page_access(PAGE)

	file_urls = _json(file_urls) or []

	if not file_urls:
		frappe.throw(_("Upload the shipment's files first."))

	files = []

	for file_url in file_urls:
		path, file_name = get_file_path(file_url)
		files.append({"path": path, "file_name": file_name, "file_url": file_url})

	job_id = frappe.generate_hash(length=12)
	_set_result(job_id, {"status": "running", "user": frappe.session.user})

	frappe.enqueue(
		"frappe_pi_validator.import_documents.read_job",
		queue="long",
		timeout=READ_TIMEOUT,
		job_id=f"import_documents_{job_id}",
		job_id_key=job_id,
		files=files,
		user=frappe.session.user,
	)

	return {"job_id": job_id}


def _set_result(job_id: str, value: dict) -> None:
	frappe.cache.set_value(CACHE.format(job_id), value, expires_in_sec=60 * 60)


@frappe.whitelist()
def read_result(job_id: str) -> dict:
	"""{"status": "running"} / {"status": "done", "files": [...]} / {"status": "error", "message"}"""

	check_page_access(PAGE)

	result = frappe.cache.get_value(CACHE.format(job_id), expires=True)

	if not result or result.get("user") != frappe.session.user:
		return {"status": "error", "message": _("The reading was not found. Read the documents again.")}

	return result


def read_job(job_id_key: str, files: list[dict], user: str) -> None:
	result = {"user": user}

	try:
		result.update(status="done", files=import_reader.read_files(files, **claude_settings()))
	except image_reader.ImageReadError as error:
		result.update(status="error", message=str(error))
	except Exception:
		frappe.log_error(title="Import Documents reading failed", message=frappe.get_traceback())
		result.update(status="error", message=_("The files could not be read. Check the Error Log."))

	_set_result(job_id_key, result)


# Page data


@frappe.whitelist(methods=["POST"])
def evaluate(files, edits=None, company: str | None = None) -> dict:
	check_page_access(PAGE)

	return build(_json(files) or [], _json(edits) or {}, company)


def build(files: list[dict], edits: dict, company: str | None = None) -> dict:
	"""Everything the page shows (and the documents are made from)."""

	use_site_brands()

	company = company or frappe.defaults.get_user_default("Company")
	documents = _documents(files)
	by_type = defaultdict(list)

	for document in documents:
		by_type[document["type"]].append(document)

	warnings = [f"{file['file_name']}: {file['error']}" for file in files if file.get("error")]
	warnings += [f"{file['file_name']}: {file['notes']}" for file in files if file.get("notes")]

	for doc_type in DOCUMENT_COLUMNS:
		if len(by_type[doc_type]) > 1:
			warnings.append(
				_("{0} {1} documents were found; the first one is used for validation.").format(
					len(by_type[doc_type]), _label(doc_type)
				)
			)

	header = _header(by_type)
	references = _references(by_type[MAPPING])
	items_by_size = item_matching.get_items_by_size()

	ci_rows = [_row(item) for document in by_type[CI] for item in document["items"]]
	ci_rows = [row for row in ci_rows if row["quantity"] > 0]
	_match_items(ci_rows, references, items_by_size, (edits.get("ci") or {}), [])

	pl_from_documents = bool(by_type[PL])

	if pl_from_documents:
		pl_rows = [_row(item) for document in by_type[PL] for item in document["items"]]
		pl_rows = [row for row in pl_rows if row["quantity"] > 0]
	else:
		pl_rows = [dict(row, container_no="", seal_no="", gross_weight=0) for row in ci_rows]

	_match_items(pl_rows, references, items_by_size, (edits.get("pl") or {}), ci_rows)
	_apply_pl_edits(pl_rows, edits)

	supplier = _supplier(header, ci_rows, edits)
	validation = _validation(by_type, supplier, company)
	title = (edits.get("title") or "").strip() or _next_title(supplier, ci_rows, company)

	lines, uncovered = _plan(supplier, company, ci_rows, pl_rows, edits.get("production_year"))

	for row in ci_rows:
		if not row["item_code"]:
			warnings.append(_("{0}: no Item found; it is left out of the Purchase Invoice.").format(row["label"]))

	for missing in uncovered:
		warnings.append(
			_("{0}: {1} pcs have no open Purchase Order quantity of {2}; left out of the Purchase Invoice.").format(
				missing["item_code"], _qty(missing["qty"]), supplier or _("the supplier")
			)
		)

	ci_total = sum(row["quantity"] for row in ci_rows)
	pl_total = sum(row["quantity"] for row in pl_rows)

	if pl_from_documents and abs(ci_total - pl_total) > 0.001:
		warnings.append(
			_("Packing List quantity {0} differs from the Commercial Invoice quantity {1}.").format(
				_qty(pl_total), _qty(ci_total)
			)
		)

	return {
		"company": company,
		"files": [
			{
				"file_name": file["file_name"],
				"file_url": file.get("file_url"),
				"error": file.get("error"),
				"documents": [
					{
						"type": document["type"],
						"label": _label(document["type"]),
						"pages": document.get("pages"),
						"count": len(document["items"]) or len(document["references"]),
					}
					for document in file.get("documents") or []
				],
			}
			for file in files
		],
		"header": dict(
			header,
			supplier=supplier,
			supplier_detected=header.get("supplier_name"),
			title=title,
			bill_no=_bill_no(header.get("invoice_no"), title),
			has_mapping=bool(by_type[MAPPING]),
			reference_count=len(references),
		),
		"validation": validation,
		"ci_items": ci_rows,
		"ci_total": {"quantity": ci_total, "amount": sum(row["amount"] for row in ci_rows)},
		"pl_items": pl_rows,
		"pl_from_documents": pl_from_documents,
		"pl_total": {"quantity": pl_total, "gross_weight": sum(row["gross_weight"] for row in pl_rows)},
		"pi_lines": lines,
		"pi_total": {"quantity": sum(line["qty"] for line in lines)},
		"charges": _charges(header),
		"warnings": warnings,
	}


def _json(value):
	if isinstance(value, str):
		return json.loads(value) if value else None

	return value


def _qty(value: float) -> str:
	return frappe.format_value(value, {"fieldtype": "Float", "precision": 0})


def _label(doc_type: str) -> str:
	return {
		CI: _("Commercial Invoice"),
		PL: _("Packing List"),
		CO: _("Certificate of Origin"),
		BL: _("Bill of Lading"),
		MAPPING: _("Item Reference Mapping"),
	}.get(doc_type, _("Other"))


def _documents(files: list[dict]) -> list[dict]:
	documents = []

	for file in files:
		for document in file.get("documents") or []:
			document.setdefault("items", [])
			document.setdefault("references", [])
			documents.append(dict(document, file_name=file["file_name"]))

	return documents


def _first(documents_by_type: dict, field: str, types: list[str]) -> str:
	for doc_type in types:
		for document in documents_by_type[doc_type]:
			if document.get(field):
				return document[field]

	return ""


def _header(by_type: dict) -> dict:
	"""Shipment fields: commercial invoice first, then the other documents."""

	order = [CI, PL, CO, BL]

	return {
		"supplier_name": _first(by_type, "supplier_name", order),
		"invoice_no": _first(by_type, "invoice_no", order),
		"invoice_date": _date(_first(by_type, "invoice_date", order)),
		"order_no": _first(by_type, "order_no", order),
		"currency": _first(by_type, "currency", [CI, PL]),
		# The bill of lading's own number wins over what other documents call it.
		"bl_no": _first(by_type, "bl_no", [BL, CI, PL]),
		"vessel": _first(by_type, "vessel", [BL, CI, PL]),
		"freight": sum(flt(document.get("freight")) for document in by_type[CI]),
		"other_charges": sum(flt(document.get("other_charges")) for document in by_type[CI]),
		"total_amount": sum(flt(document.get("total_amount")) for document in by_type[CI]),
	}


def _date(value: str) -> str | None:
	if not value:
		return None

	try:
		return str(getdate(value))
	except (frappe.ValidationError, ValueError, TypeError):
		return None


def _key(value: Any) -> str:
	return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _row(item: dict) -> dict:
	"""A document line in the PI Validator's item fields (for item matching)."""

	load_index = (item.get("load_index") or "").upper() or None
	speed_rating = (item.get("speed_rating") or "").upper() or None
	quantity = flt(item.get("quantity"))
	amount = flt(item.get("amount"))
	unit_price = flt(item.get("unit_price")) or (amount / quantity if quantity else 0)
	year = re.search(r"(19|20)\d{2}", item.get("production_year") or "")

	row = {
		"ref": item.get("ref") or None,
		"brand": canonical_brand(item.get("brand")) or None,
		"brand_as_written": item.get("brand") or None,
		"size": format_size(item.get("size")) or item.get("size") or None,
		"pattern": item.get("pattern") or None,
		"load_index": load_index,
		"speed_rating": speed_rating,
		"load_speed_rating": f"{load_index or ''}{speed_rating or ''}" or None,
		"pr": normalize_pr(item.get("pr")) or None,
		"description": item.get("description") or None,
		"quantity": quantity,
		"unit_price": unit_price,
		"amount": amount or quantity * unit_price,
		"container_no": _key(item.get("container_no")) or None,
		"seal_no": item.get("seal_no") or None,
		"production_year": year.group(0) if year else None,
		"gross_weight": flt(item.get("gross_weight")),
	}
	row["label"] = item_matching.tire_label(dict(row, brand=row["brand"] or row["brand_as_written"])) or row["ref"]

	return row


def _references(documents: list[dict]) -> dict[str, str]:
	"""Item Reference Mapping: reference key -> Item code."""

	references = {}
	items_by_size = None

	for document in documents:
		for reference in document["references"]:
			key = _key(reference.get("reference"))

			if not key:
				continue

			item_code = None

			for code in (reference.get("item_code"), reference.get("reference")):
				if code and frappe.db.exists("Item", code):
					item_code = code
					break

			if not item_code and reference.get("item_name"):
				item_code = frappe.db.get_value("Item", {"item_name": reference["item_name"], "disabled": 0})

			if not item_code and reference.get("size"):
				items_by_size = items_by_size or item_matching.get_items_by_size()
				match = item_matching.match_item(
					{
						"size": format_size(reference["size"]),
						"pattern": reference.get("pattern"),
						"brand": canonical_brand(reference.get("brand")),
					},
					items_by_size,
				)
				item_code = match and match["item_code"]

			if item_code:
				references[key] = item_code

	return references


def _match_items(rows: list[dict], references: dict, items_by_size: dict, manual: dict, ci_rows: list[dict]):
	"""
	item_code / item_name / matched_by of each row: chosen on the page,
	else the mapping file (by reference), else the same line of the
	commercial invoice (packing list rows), else size + pattern.
	"""

	for index, row in enumerate(rows):
		chosen = (manual.get(str(index)) or {}).get("item_code")
		item_code, matched_by = None, None

		if chosen and frappe.db.exists("Item", chosen):
			item_code, matched_by = chosen, "manual"
		elif row["ref"] and _key(row["ref"]) in references:
			item_code, matched_by = references[_key(row["ref"])], "mapping"
		else:
			same = _same_ci_row(row, ci_rows)

			if same and same["item_code"]:
				item_code, matched_by = same["item_code"], "invoice"
			else:
				match = item_matching.match_item(row, items_by_size)

				if match:
					item_code, matched_by = match["item_code"], "size_pattern"

		row["item_code"] = item_code
		row["item_name"] = item_code and frappe.db.get_value("Item", item_code, "item_name")
		row["matched_by"] = matched_by


def _same_ci_row(row: dict, ci_rows: list[dict]) -> dict | None:
	for ci_row in ci_rows:
		if row["ref"] and _key(row["ref"]) == _key(ci_row["ref"]):
			return ci_row

	for ci_row in ci_rows:
		if (
			_key(row["size"]) == _key(ci_row["size"])
			and _key(row["pattern"]) == _key(ci_row["pattern"])
			and _key(row["pr"]) == _key(ci_row["pr"])
		):
			return ci_row

	return None


def _apply_pl_edits(rows: list[dict], edits: dict) -> None:
	changes = edits.get("pl") or {}
	default_year = edits.get("production_year") or None

	for index, row in enumerate(rows):
		change = changes.get(str(index)) or {}

		if change.get("cntr_no") is not None:
			row["container_no"] = _key(change["cntr_no"]) or None

		if change.get("production_year"):
			row["production_year"] = change["production_year"]

		if not row["production_year"]:
			row["production_year"] = default_year
			row["year_from_default"] = bool(default_year)

		problems = []

		if not row["item_code"]:
			problems.append(_("No item"))

		if not row["production_year"]:
			problems.append(_("No production year"))
		elif not frappe.db.exists("Production Year", row["production_year"]):
			problems.append(_("Production Year {0} not found").format(row["production_year"]))

		if not row["container_no"]:
			problems.append(_("No container no."))
		elif len(row["container_no"]) != CONTAINER_NO_LENGTH:
			problems.append(_("Container no. must have {0} characters").format(CONTAINER_NO_LENGTH))

		row["problems"] = problems


def _supplier(header: dict, ci_rows: list[dict], edits: dict) -> str | None:
	if edits.get("supplier") and frappe.db.exists("Supplier", edits["supplier"]):
		return edits["supplier"]

	if not header.get("supplier_name"):
		return None

	brands = {str(row["brand"] or row["brand_as_written"] or "").upper() for row in ci_rows} - {""}

	for row in ci_rows:
		if row["item_code"]:
			brand = frappe.db.get_value("Item", row["item_code"], "brand")
			if brand:
				brands.add(brand.upper())

	match = invoice_info.match_supplier(header["supplier_name"], brands)

	return match and match["supplier"]


# Validation


def _same_name(a: str, b: str) -> bool:
	return invoice_info._name_score(a, b) >= invoice_info.NAME_THRESHOLD


def _same_id(a: str, b: str) -> bool:
	return _key(a) == _key(b)


def _validation(by_type: dict, supplier: str | None, company: str | None) -> list[dict]:
	"""
	One row per checked field: the ERPNext value and each document's,
	each cell green (matches), red (does not) or yellow (missing).
	"""

	supplier_doc = supplier and frappe.db.get_value("Supplier", supplier, ["supplier_name", "tax_id"], as_dict=True)
	company_doc = company and frappe.db.get_value("Company", company, ["company_name", "tax_id"], as_dict=True)

	supplier_company = supplier_doc and (supplier_doc.supplier_name or supplier).partition(" | ")[0].strip()

	checks = [
		("supplier_name", _("Supplier name"), True, supplier_company, _same_name),
		("supplier_id", _("Supplier ID number"), True, supplier_doc and supplier_doc.tax_id, _same_id),
		("buyer_name", _("Company name"), True, company_doc and company_doc.company_name, _same_name),
		("buyer_tax_id", _("Company tax number (TRN)"), True, company_doc and company_doc.tax_id, _same_id),
		("invoice_no", _("Invoice No"), False, None, _same_id),
		("bl_no", _("B/L No"), False, None, _same_id),
	]

	rows = []

	for field, label, in_erpnext, erp_value, same in checks:
		values = {doc_type: (by_type[doc_type][0].get(field) or "") if by_type[doc_type] else None for doc_type in DOCUMENT_COLUMNS}

		# Compared with ERPNext, else with the document that owns the
		# value (the bill of lading's own B/L No, the invoice's others).
		order = [BL, CI, PL, CO] if field == "bl_no" else [CI, PL, CO, BL]
		reference = erp_value or next((values[doc_type] for doc_type in order if values[doc_type]), None)
		cells = {}

		for doc_type, value in values.items():
			if value is None:
				cells[doc_type] = {"value": None, "status": None}  # not uploaded
			elif not value:
				cells[doc_type] = {"value": "", "status": YELLOW}
			else:
				cells[doc_type] = {"value": value, "status": GREEN if same(value, reference) else RED}

		erp_cell = {"value": erp_value or "", "status": None} if in_erpnext else None

		if in_erpnext and not erp_value:
			erp_cell["status"] = YELLOW

		statuses = [cell["status"] for cell in cells.values() if cell["status"]]

		if erp_cell and erp_cell["status"]:
			statuses.append(erp_cell["status"])

		if RED in statuses:
			status = RED
		elif not any(status == GREEN for status in statuses) or YELLOW in statuses:
			status = YELLOW
		else:
			status = GREEN

		rows.append({"field": field, "label": label, "erpnext": erp_cell, "documents": cells, "status": status})

	return rows


# Title, bill no


def _brand(supplier: str | None, ci_rows: list[dict]) -> str | None:
	"""
	Full brand of the shipment title, as the site writes it: the Brand of
	the invoice's items (most pieces), by base name (GOODRIDE-TH ->
	GOODRIDE); else the brand written in the invoice; else the
	supplier's brand (COMPANY | BRAND).
	"""

	pieces = defaultdict(float)

	for row in ci_rows:
		if row["item_code"]:
			brand = frappe.db.get_value("Item", row["item_code"], "brand")
			if brand:
				pieces[base_name(brand).upper()] += row["quantity"]

	if not pieces:
		for row in ci_rows:
			brand = row["brand"] or row["brand_as_written"]
			if brand:
				pieces[base_name(brand).upper()] += row["quantity"]

	if pieces:
		return max(pieces, key=pieces.get)

	if supplier:
		brand = (frappe.db.get_value("Supplier", supplier, "supplier_name") or supplier).partition(" | ")[2].strip()
		if brand:
			return base_name(brand).upper()

	return None


def _next_title(supplier: str | None, ci_rows: list[dict], company: str | None) -> str | None:
	"""BRAND n: the brand's next shipment number (Purchase Invoices and Packing Lists)."""

	brand = _brand(supplier, ci_rows)

	if not brand:
		return None

	pattern = re.compile(rf"^{re.escape(brand)}\s+(\d+)\s*$", re.IGNORECASE)
	titles = frappe.get_all(
		"Purchase Invoice",
		filters={"title": ["like", f"{brand} %"], "docstatus": ["<", 2], "company": company},
		pluck="title",
		limit_page_length=0,
	)

	if frappe.db.exists("DocType", PACKING_LIST):
		titles += frappe.get_all(
			PACKING_LIST,
			filters={"title": ["like", f"{brand} %"], "docstatus": ["<", 2]},
			pluck="title",
			limit_page_length=0,
		)

	numbers = [cint(match.group(1)) for match in (pattern.match(title or "") for title in titles) if match]

	return f"{brand} {max(numbers, default=0) + 1}"


def _bill_no(invoice_no: str | None, title: str | None) -> str | None:
	if not invoice_no:
		return None

	return f"{invoice_no} ({title})" if title else invoice_no


# FIFO over open Purchase Orders


def fifo_query() -> str:
	"""The pending Purchase Order Item query, as given (sql/ppoi.sql)."""

	global _fifo_query

	if _fifo_query is None:
		with open(frappe.get_app_path("frappe_pi_validator", "sql", "ppoi.sql")) as sql:
			_fifo_query = sql.read()

	return _fifo_query


def open_order_rows(item_code: str, supplier: str, company: str | None) -> list[dict]:
	"""The item's open Purchase Order rows of the supplier, oldest first (query order)."""

	rows = frappe.db.sql(fifo_query(), (item_code, item_code, item_code), as_dict=True)
	rows = [row for row in rows if row.supplier == supplier]

	if company:
		companies = {}
		for row in rows:
			if row.purchase_order not in companies:
				companies[row.purchase_order] = frappe.db.get_value("Purchase Order", row.purchase_order, "company")
		rows = [row for row in rows if companies[row.purchase_order] == company]

	return rows


def _plan(
	supplier: str | None, company: str | None, ci_rows: list[dict], pl_rows: list[dict], default_year: str | None
) -> tuple[list[dict], list[dict]]:
	"""
	Purchase Invoice lines: each invoice line's quantity (at the invoice
	rate), split by production year as packed, taken from the supplier's
	open Purchase Order rows oldest first. Quantity without an open row
	is returned as uncovered (left out).
	"""

	lines, uncovered = [], []

	if not supplier:
		return lines, uncovered

	item_order = []
	for row in ci_rows:
		if row["item_code"] and row["item_code"] not in item_order:
			item_order.append(row["item_code"])

	for item_code in item_order:
		years = deque(
			[row["production_year"], row["quantity"]]
			for row in pl_rows
			if row["item_code"] == item_code and row["production_year"]
		)

		segments = []

		for row in ci_rows:
			if row["item_code"] != item_code:
				continue

			remaining = row["quantity"]

			while remaining > 0:
				if years:
					year, qty = years[0]
					take = min(qty, remaining)
					years[0][1] -= take

					if years[0][1] <= 0:
						years.popleft()
				else:
					year, take = default_year, remaining

				segments.append({"rate": row["unit_price"], "year": year, "qty": take})
				remaining -= take

		orders = deque([order, flt(order.remaining_qty)] for order in open_order_rows(item_code, supplier, company))

		for segment in segments:
			remaining = segment["qty"]

			while remaining > 0 and orders:
				order, open_qty = orders[0]
				take = min(open_qty, remaining)

				_add_line(lines, order, segment, take)

				orders[0][1] -= take
				remaining -= take

				if orders[0][1] <= 0:
					orders.popleft()

			if remaining > 0:
				uncovered.append({"item_code": item_code, "qty": remaining})

	return lines, _merge_uncovered(uncovered)


def _add_line(lines: list[dict], order, segment: dict, qty: float) -> None:
	for line in lines:
		if (
			line["po_detail"] == order.purchase_order_item
			and line["production_year"] == segment["year"]
			and line["rate"] == segment["rate"]
		):
			line["qty"] += qty
			return

	lines.append(
		{
			"item_code": order.item_code,
			"item_name": order.item_name,
			"production_year": segment["year"],
			"purchase_order": order.purchase_order,
			"po_detail": order.purchase_order_item,
			"order_confirmation_no": order.order_confirmation_no,
			"order_confirmation_date": order.order_confirmation_date and str(order.order_confirmation_date),
			"open_qty": flt(order.remaining_qty),
			"qty": qty,
			"rate": segment["rate"],
			"po_rate": flt(order.rate),
		}
	)


def _merge_uncovered(uncovered: list[dict]) -> list[dict]:
	merged = {}

	for row in uncovered:
		merged[row["item_code"]] = merged.get(row["item_code"], 0) + row["qty"]

	return [{"item_code": code, "qty": qty} for code, qty in merged.items()]


def _charges(header: dict) -> list[dict]:
	charges = []

	if flt(header.get("freight")):
		charges.append({"description": "Freight", "amount": flt(header["freight"])})

	if flt(header.get("other_charges")):
		charges.append({"description": "Other Charges", "amount": flt(header["other_charges"])})

	return charges


def _charge_account(company: str, description: str) -> str | None:
	"""
	Account of the charge: site_config "import_documents_charge_account",
	else the account of the company's latest Purchase Invoice charge with
	that description (Actual, Valuation and Total), else of any such charge.
	"""

	account = frappe.conf.get("import_documents_charge_account")

	if account:
		return account

	for description_filter in (description, None):
		conditions = "and t.description = %(description)s" if description_filter else ""
		found = frappe.db.sql(
			f"""
			select t.account_head
			from `tabPurchase Taxes and Charges` t
			inner join `tabPurchase Invoice` pi on pi.name = t.parent
			where t.parenttype = 'Purchase Invoice'
				and pi.company = %(company)s
				and pi.docstatus = 1
				and t.charge_type = 'Actual'
				and t.category = 'Valuation and Total'
				{conditions}
			order by pi.posting_date desc, pi.creation desc
			limit 1
			""",
			{"company": company, "description": description_filter},
		)

		if found:
			return found[0][0]

	return None


# Creation (drafts only)


@frappe.whitelist(methods=["POST"])
def create_purchase_invoice(files, edits=None, company: str | None = None) -> str:
	check_page_access(PAGE)
	frappe.has_permission("Purchase Invoice", "create", throw=True)

	data = build(_json(files) or [], _json(edits) or {}, company)
	header = data["header"]
	company = data["company"]

	if not header["supplier"]:
		frappe.throw(_("Choose the Supplier."))

	if not header["invoice_no"]:
		frappe.throw(_("The Commercial Invoice number was not found."))

	if not header["title"]:
		frappe.throw(_("Enter the shipment title."))

	if not data["pi_lines"]:
		frappe.throw(_("No invoice line has an open Purchase Order quantity of {0}.").format(header["supplier"]))

	missing_year = sorted({line["item_code"] for line in data["pi_lines"] if not line["production_year"]})

	if missing_year:
		frappe.throw(
			_("Enter the production year of: {0}").format(", ".join(missing_year)), title=_("Production Year")
		)

	existing = frappe.db.get_value(
		"Purchase Invoice",
		{
			"supplier": header["supplier"],
			"docstatus": ["<", 2],
			"bill_no": ["like", f"{header['invoice_no']}%"],
		},
	)

	if existing:
		frappe.throw(
			_("Purchase Invoice {0} already exists for invoice {1}.").format(
				frappe.utils.get_link_to_form("Purchase Invoice", existing), header["invoice_no"]
			)
		)

	pi = frappe.new_doc("Purchase Invoice")
	pi.company = company
	pi.supplier = header["supplier"]
	pi.posting_date = nowdate()
	pi.set_posting_time = 1
	pi.bill_no = header["bill_no"]
	pi.bill_date = header["invoice_date"] or nowdate()
	pi.title = header["title"]

	meta = frappe.get_meta("Purchase Invoice")

	if header.get("bl_no") and meta.has_field("bol_no"):
		pi.bol_no = header["bl_no"]

	if meta.has_field("shipping_status"):
		pi.shipping_status = "Shipped" if header.get("bl_no") else "Ready"

	_set_currency(pi, header.get("currency"))

	for line in data["pi_lines"]:
		po_item = frappe.db.get_value(
			"Purchase Order Item",
			line["po_detail"],
			["uom", "conversion_factor", "warehouse", "cost_center", "project"],
			as_dict=True,
		)

		pi.append(
			"items",
			{
				"item_code": line["item_code"],
				"qty": line["qty"],
				"rate": line["rate"],
				"uom": po_item.uom,
				"conversion_factor": po_item.conversion_factor,
				"warehouse": po_item.warehouse,
				"cost_center": po_item.cost_center,
				"project": po_item.project,
				"purchase_order": line["purchase_order"],
				"po_detail": line["po_detail"],
				"production_year": line["production_year"],
			},
		)

	for charge in data["charges"]:
		account = _charge_account(company, charge["description"])

		if not account:
			frappe.throw(
				_("No account found for {0}. Set import_documents_charge_account in site_config.json.").format(
					charge["description"]
				)
			)

		pi.append(
			"taxes",
			{
				"charge_type": "Actual",
				"category": "Valuation and Total",
				"add_deduct_tax": "Add",
				"account_head": account,
				"description": charge["description"],
				"tax_amount": charge["amount"],
			},
		)

	pi.set_missing_values()
	pi.insert()

	return pi.name


def _set_currency(pi, currency: str | None) -> None:
	if not currency or not frappe.db.exists("Currency", currency):
		return

	pi.currency = currency
	company_currency = frappe.get_cached_value("Company", pi.company, "default_currency")

	if currency != company_currency:
		from erpnext.setup.utils import get_exchange_rate

		pi.conversion_rate = get_exchange_rate(currency, company_currency, pi.posting_date)


@frappe.whitelist(methods=["POST"])
def create_packing_list(files, purchase_invoice: str, edits=None, company: str | None = None) -> str:
	"""
	Draft Packing List of the Purchase Invoice: the packed rows
	(container, item, production year), taken up to the invoice's
	quantity of each item and year, so its totals equal the invoice's.
	"""

	check_page_access(PAGE)

	if not frappe.db.exists("DocType", PACKING_LIST):
		frappe.throw(_("The Packing List DocType is not installed on this site."))

	frappe.has_permission(PACKING_LIST, "create", throw=True)

	pi = frappe.get_doc("Purchase Invoice", purchase_invoice)
	pi.check_permission("read")

	if pi.docstatus == 2:
		frappe.throw(_("Purchase Invoice {0} is cancelled.").format(pi.name))

	existing = frappe.db.get_value(PACKING_LIST, {"purchase_invoice": pi.name, "docstatus": ["<", 2]})

	if existing:
		frappe.throw(
			_("Packing List {0} already exists for {1}.").format(
				frappe.utils.get_link_to_form(PACKING_LIST, existing), pi.name
			)
		)

	data = build(_json(files) or [], _json(edits) or {}, company or pi.company)

	invoiced = defaultdict(float)

	for item in pi.items:
		invoiced[(item.item_code, item.get("production_year"))] += flt(item.qty)

	packed = {}
	problems = []

	for index, row in enumerate(data["pl_items"]):
		key = (row["item_code"], row["production_year"])

		if key not in invoiced or invoiced[key] <= 0:
			continue

		if row["problems"]:
			problems.append(_("Row {0} ({1}): {2}").format(index + 1, row["label"], ", ".join(row["problems"])))
			continue

		take = min(row["quantity"], invoiced[key])
		invoiced[key] -= take

		packed_key = (row["container_no"], row["item_code"], row["production_year"])
		packed[packed_key] = packed.get(packed_key, 0) + take

	if problems:
		frappe.throw("<br>".join(problems), title=_("Fix the Packing List rows"))

	short = [(item_code, year, qty) for (item_code, year), qty in invoiced.items() if qty > 0.001]

	if short:
		frappe.throw(
			"<br>".join(
				_("{0} ({1}): {2} pcs invoiced but not packed").format(item_code, year or "-", _qty(qty))
				for item_code, year, qty in short
			),
			title=_("Packing List does not cover the invoice"),
		)

	pl = frappe.new_doc(PACKING_LIST)
	pl.title = pi.title
	pl.trasnaction_date = pi.bill_date or pi.posting_date
	pl.supplier = pi.supplier
	pl.purchase_invoice = pi.name

	for (container_no, item_code, year), qty in packed.items():
		pl.append(
			"items",
			{
				"item_code": item_code,
				"production_year": year,
				"qty": qty,
				"cntr_no": container_no,
				"purchase_invoice": pi.name,
			},
		)

	pl.total_quantity = sum(qty for qty in packed.values())
	pl.insert()

	return pl.name
