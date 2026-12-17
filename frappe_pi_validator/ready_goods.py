"""
Ready Goods: compare the quantities of a supplier's ready goods file
(shipment plan, back order, production plan...) with the supplier's
pending Purchase Order quantities. Only quantities are compared, no
prices.

The file is extracted and its rows matched to Item codes the same way
as the PI Validator (pi_extractor, item_matching); rows are grouped by
item code with their quantities summed.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.utils import flt

from frappe_pi_validator.item_matching import _category, _group_file_rows, _number, _pattern_category


def compare(rows: list[dict], supplier: str | None = None) -> list[dict]:
	"""
	Matching table rows: one per item code (file quantities summed),
	plus one per file row without an item code.
	"""

	file_items, unmatched = _group_file_rows(rows)

	result = []

	for item_code, file_item in file_items.items():
		result.append(
			{
				"item_code": item_code,
				"item_name": file_item["item_name"],
				"tire_size": file_item["tire_size"],
				"pattern": file_item["pattern"],
				"file_qty": file_item["qty"],
				"ref_qty": None,
				"file_rows": file_item["file_rows"],
				"manual": file_item["manual"],
				"pattern_score": file_item["pattern_score"],
				"categories": [_pattern_category(file_item)],
				"status": None,
			}
		)

	for file_item in unmatched:
		result.append(
			{
				"item_code": None,
				"item_name": None,
				"tire_size": file_item["tire_size"],
				"tire_label": file_item["tire_label"],
				"pattern": file_item["pattern"],
				"file_qty": file_item["qty"],
				"ref_qty": None,
				"file_rows": file_item["file_rows"],
				"categories": [_category("no_item", file_item["tire_label"])],
				"status": "red",
			}
		)

	if supplier:
		result = compare_quantities(result, supplier)

	return result


PENDING_QTY_QUERY = """
WITH
pending_purchase_order_item AS (
	SELECT poi.name AS purchase_order_item,
		poi.parent AS purchase_order,
		poi.item_code,
		poi.qty
	FROM `tabPurchase Order Item` poi
	INNER JOIN `tabPurchase Order` po ON poi.parent = po.name
	WHERE poi.docstatus = 1
		AND po.supplier = %(supplier)s
	UNION ALL
	SELECT pii.po_detail AS purchase_order_item,
		pii.purchase_order,
		pii.item_code,
		pii.qty * -1 AS qty
	FROM `tabPurchase Invoice Item` pii
	INNER JOIN `tabPurchase Invoice` pi ON pii.parent = pi.name
	WHERE pii.docstatus = 1
		AND pii.purchase_order IS NOT NULL
		AND pii.purchase_order != ''
		AND pi.supplier = %(supplier)s
),
data AS (
	SELECT ppoi.purchase_order,
		po.supplier,
		ppoi.item_code,
		i.item_name,
		i.brand,
		i.tire_size,
		i.ply_rating,
		i.tire_pattern,
		i.load_index,
		i.speed_symbol,
		sum(ppoi.qty) AS remaining_qty
	FROM pending_purchase_order_item ppoi
	INNER JOIN `tabPurchase Order` po ON ppoi.purchase_order = po.name
	INNER JOIN `tabPurchase Order Item` poi ON ppoi.purchase_order_item = poi.name
	INNER JOIN `tabItem` i ON ppoi.item_code = i.name
	WHERE po.docstatus = 1
		AND poi.docstatus = 1
		AND po.status != 'Closed'
		AND po.closed = 0
		AND po.supplier = %(supplier)s
	GROUP BY ppoi.purchase_order, po.supplier, ppoi.item_code
	HAVING sum(ppoi.qty) > 0
)
SELECT supplier,
	item_code,
	item_name,
	brand,
	tire_size,
	ply_rating,
	tire_pattern,
	load_index,
	speed_symbol,
	sum(remaining_qty) AS remaining_qty
FROM data
GROUP BY supplier, item_code
"""

# key: (label, color), shown with the item categories of item_matching.
QTY_CATEGORIES = {
	"qty_matched": ("Quantity Matched", "green"),
	"qty_mismatch": ("Quantity Mismatch", "orange"),
	"not_pending": ("No Pending Order", "red"),
	"not_in_file": ("Not in File", "red"),
}


def _qty_category(key: str, detail: str | None = None) -> dict:
	label, color = QTY_CATEGORIES[key]
	return {"key": key, "label": _(label), "color": color, "detail": detail}


def pending_quantities(supplier: str) -> dict[str, dict]:
	"""
	{item_code: row} of the supplier's pending quantities: submitted,
	not closed Purchase Orders minus their submitted Purchase Invoices,
	only items with a remaining quantity above 0.
	"""

	frappe.has_permission("Purchase Order", "read", throw=True)

	rows = frappe.db.sql(PENDING_QTY_QUERY, {"supplier": supplier}, as_dict=True)

	return {row.item_code: row for row in rows}


def compare_quantities(rows: list[dict], supplier: str) -> list[dict]:
	"""
	File quantity of each item vs the supplier's pending quantity
	(pending_quantities):

	    Quantity Matched / Quantity Mismatch   item pending, same / other qty
	    No Pending Order                       item in the file, not pending
	    Not in File                            item pending, not in the file

	status: red (missing on a side, or no item code), orange (quantity
	differs), green (matched).
	"""

	pending = pending_quantities(supplier)

	for row in rows:
		item = pending.get(row["item_code"]) if row["item_code"] else None

		if not row["item_code"]:
			pass
		elif not item:
			row["categories"].append(_qty_category("not_pending"))
		elif flt(row["file_qty"], 3) == flt(item.remaining_qty, 3):
			row["ref_qty"] = flt(item.remaining_qty)
			row["categories"].append(_qty_category("qty_matched"))
		else:
			row["ref_qty"] = flt(item.remaining_qty)
			row["categories"].append(
				_qty_category(
					"qty_mismatch",
					_("File {0} / Pending {1}").format(
						_number(row["file_qty"], 0), _number(item.remaining_qty, 0)
					),
				)
			)

		row["status"] = _status(row["categories"])

	in_file = {row["item_code"] for row in rows if row["item_code"]}

	for item_code, item in pending.items():
		if item_code in in_file:
			continue

		rows.append(
			{
				"item_code": item_code,
				"item_name": item.item_name,
				"tire_size": item.tire_size,
				"pattern": item.tire_pattern,
				"file_qty": None,
				"ref_qty": flt(item.remaining_qty),
				"file_rows": [],
				"categories": [_qty_category("not_in_file")],
				"status": "red",
			}
		)

	return rows


def _status(categories: list[dict]) -> str:
	colors = {category["color"] for category in categories}

	if "red" in colors:
		return "red"

	return "orange" if "orange" in colors else "green"
