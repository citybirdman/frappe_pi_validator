"""
Match extracted PI rows to Item records and compare them with a
Material Request.

Item match rules (Item fields):

    tire size     tire_size      mandatory, 100%
    pattern       tire_pattern   mandatory, similarity >= 70%
    brand         brand          optional, 100%
    PR            ply_rating     optional, 100%
    load index    load_index     optional, 100%
    speed rating  speed_symbol   optional, 100%

All items with the tire size are taken, those with a pattern under 70%
are dropped, and the one matching the most optional fields wins (ties
go to the closer pattern).

A row with manual_item_code (chosen on the page) uses that Item
instead.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

import frappe
from frappe import _
from frappe.utils import flt, fmt_money
from rapidfuzz import fuzz

from frappe_pi_validator.extraction.services.table.brands import base_name
from frappe_pi_validator.extraction.services.table.normalizers import format_size

PATTERN_THRESHOLD = 50

# (extracted field, Item field)
OPTIONAL_FIELDS = [
	("brand", "brand"),
	("pr", "ply_rating"),
	("load_index", "load_index"),
	("speed_rating", "speed_symbol"),
]

ITEM_FIELDS = [
	"name",
	"item_name",
	"tire_size",
	"tire_pattern",
	"brand",
	"ply_rating",
	"load_index",
	"speed_symbol",
]

GREEN = "green"
ORANGE = "orange"
RED = "red"


def _text(value: Any) -> str:
	return re.sub(r"\s+", " ", str(value or "")).strip().upper()


def _size_key(value: Any) -> str:
	"""Same notation on both sides: 205/55 R16 == 205/55R16."""

	return format_size(_text(value)) or ""


def _pattern_key(value: Any) -> str:
	"""GREEN-Max HP010 == GREEN MAX HP010."""

	return re.sub(r"[^A-Z0-9]+", " ", _text(value)).strip()


def pattern_score(a: Any, b: Any) -> float:
	a, b = _pattern_key(a), _pattern_key(b)

	if not a or not b:
		return 0.0

	return fuzz.ratio(a, b)


def get_items_by_size() -> dict[str, list[dict]]:
	items = frappe.get_all(
		"Item",
		filters={"disabled": 0, "has_variants": 0, "tire_size": ["is", "set"]},
		fields=ITEM_FIELDS,
		limit_page_length=0,
	)

	by_size = defaultdict(list)

	for item in items:
		by_size[_size_key(item.tire_size)].append(item)

	return by_size


def _same_value(field: str, value: Any, item_value: Any) -> bool:
	"""
	100% match. A brand given by its base name (GOODRIDE, when the
	Brand list has GOODRIDE-TH and GOODRIDE-TBR (TH)) matches each
	record of that base.
	"""

	if _text(value) == _text(item_value):
		return True

	return field == "brand" and bool(item_value) and _text(value) == _text(base_name(item_value))


def match_item(row: dict, items_by_size: dict[str, list[dict]]) -> dict | None:
	"""Best Item for an extracted row, or None."""

	size = _size_key(row.get("size"))

	if not size or not row.get("pattern"):
		return None

	best = None
	best_rank = None

	for item in items_by_size.get(size, []):
		score = pattern_score(row.get("pattern"), item.tire_pattern)

		if score < PATTERN_THRESHOLD:
			continue

		matched = sum(
			1
			for row_field, item_field in OPTIONAL_FIELDS
			if _text(row.get(row_field)) and _same_value(row_field, row.get(row_field), item.get(item_field))
		)

		rank = (matched, score)

		if best_rank is None or rank > best_rank:
			best, best_rank = item, rank

	if not best:
		return None

	return {
		"item_code": best.name,
		"item_name": best.item_name,
		"pattern_score": round(best_rank[1], 1),
		"optional_matches": best_rank[0],
	}


def tire_label(row: dict) -> str:
	"""BRAND - SIZE - LOAD/SPEED - PATTERN - SIDEWALL (empty parts left out)."""

	load_speed = row.get("load_speed_rating") or f"{row.get('load_index') or ''}{row.get('speed_rating') or ''}"
	parts = [row.get("brand"), row.get("size"), load_speed, row.get("pattern"), row.get("sidewall")]

	return " - ".join(str(part).strip() for part in parts if part and str(part).strip())


def evaluate_items(rows: list[dict]) -> list[dict]:
	"""
	rows with item_code / item_name / pattern_score / manual set
	(item_code None when unmatched) and tire_label.
	"""

	items_by_size = get_items_by_size()

	for row in rows:
		row["tire_label"] = tire_label(row)
		manual = row.get("manual_item_code")

		if manual and frappe.db.exists("Item", manual):
			row["item_code"] = manual
			row["item_name"] = frappe.db.get_value("Item", manual, "item_name")
			row["pattern_score"] = None
			row["manual"] = 1
			continue

		match = match_item(row, items_by_size) or {}
		row["item_code"] = match.get("item_code")
		row["item_name"] = match.get("item_name")
		row["pattern_score"] = match.get("pattern_score")
		row["manual"] = 0

	return rows


def _rate(qty: float, amount: float, rates: list[float]) -> float | None:
	"""One rate for grouped rows: the common rate, else the average."""

	rates = [flt(r) for r in rates if r is not None]

	if rates and len(set(rates)) == 1:
		return rates[0]

	if qty:
		return flt(amount / qty, 4)

	return None


def _group_file_rows(rows: list[dict]) -> tuple[dict[str, dict], list[dict]]:
	"""
	(rows by item code with summed qty, rows without item code).

	file_rows: indexes of the extracted rows behind each entry, so the
	page can change their item code. pattern_score: the lowest of the
	group, None when an item code was chosen manually.
	"""

	grouped: dict[str, dict] = {}
	unmatched = []

	for index, row in enumerate(rows):
		qty = flt(row.get("quantity"))
		rate = row.get("unit_price")
		amount = flt(row.get("amount")) or qty * flt(rate)

		if not row.get("item_code"):
			unmatched.append(
				{
					"tire_size": row.get("size"),
					"tire_label": row.get("tire_label"),
					"pattern": row.get("pattern"),
					"qty": qty,
					"rate": rate,
					"file_rows": [index],
				}
			)
			continue

		group = grouped.setdefault(
			row["item_code"],
			{
				"item_name": row.get("item_name"),
				"tire_size": row.get("size"),
				"pattern": row.get("pattern"),
				"qty": 0.0,
				"amount": 0.0,
				"rates": [],
				"file_rows": [],
				"scores": [],
				"manual": 0,
			},
		)
		group["qty"] += qty
		group["amount"] += amount
		group["rates"].append(rate)
		group["file_rows"].append(index)
		group["manual"] = group["manual"] or row.get("manual") or 0

		if row.get("pattern_score") is not None:
			group["scores"].append(row["pattern_score"])

	for group in grouped.values():
		group["rate"] = _rate(group["qty"], group["amount"], group.pop("rates"))
		scores = group.pop("scores")
		group["pattern_score"] = min(scores) if scores and not group["manual"] else None

	return grouped, unmatched


def _material_request_items(material_request: str) -> dict[str, dict]:
	doc = frappe.get_doc("Material Request", material_request)
	doc.check_permission("read")

	grouped: dict[str, dict] = {}

	for item in doc.items:
		# mr_item: the item's (first) Material Request Item row, linked
		# from the Purchase Order Item.
		group = grouped.setdefault(
			item.item_code,
			{"item_name": item.item_name, "qty": 0.0, "amount": 0.0, "rates": [], "mr_item": item.name},
		)
		group["qty"] += flt(item.qty)
		group["amount"] += flt(item.amount) or flt(item.qty) * flt(item.rate)
		group["rates"].append(item.rate)

	for group in grouped.values():
		group["rate"] = _rate(group["qty"], group["amount"], group.pop("rates"))

	return grouped


def _same(a, b, precision: int) -> bool:
	return flt(a, precision) == flt(b, precision)


# Categories of the matching table: key: (label, color). A row has one
# item category and, with a Material Request, one per check, all shown.
CATEGORIES = {
	"pattern_full": ("Pattern Fully Matched", "green"),
	"pattern_partial": ("Pattern Partly Matched", "yellow"),
	"item_manual": ("Item Chosen Manually", "blue"),
	"no_item": ("No Item Code", "red"),
	"not_in_mr": ("Not in Material Request", "red"),
	"not_in_file": ("Not in File", "red"),
	"qty_matched": ("Quantity Matched", "green"),
	"qty_mismatch": ("Quantity Mismatch", "orange"),
	"price_matched": ("Price Matched", "green"),
	"price_mismatch": ("Price Mismatch", "orange"),
}


def _category(key: str, detail: str | None = None) -> dict:
	label, color = CATEGORIES[key]
	return {"key": key, "label": _(label), "color": color, "detail": detail}


def _pattern_category(file_item: dict) -> dict:
	"""Fully (100%) or partly (70-99%) matched pattern, or chosen manually."""

	if file_item["manual"]:
		return _category("item_manual")

	score = flt(file_item["pattern_score"])

	if score >= 100:
		return _category("pattern_full")

	return _category("pattern_partial", f"{score:g}%")


def _status(categories: list[dict], material_request: str | None) -> str | None:
	"""Row color: red if any red, orange if any orange, else green (with an MR)."""

	colors = {category["color"] for category in categories}

	if RED in colors:
		return RED

	if not material_request:
		return None

	return ORANGE if ORANGE in colors else GREEN


def _number(value, precision: int) -> str:
	return fmt_money(flt(value, precision), precision=precision)


def compare(rows: list[dict], material_request: str | None = None) -> list[dict]:
	"""
	Comparison table rows (one per item code), each with categories:

	    item          Pattern Fully Matched (100%) / Partly Matched (70-99%) /
	                  Item Chosen Manually / No Item Code
	    with an MR    Not in Material Request / Not in File, or
	                  Quantity Matched / Mismatch and Price Matched / Mismatch
	                  (file unit price vs Material Request rate)

	status: red (missing on a side, or no item code), orange (quantity or
	price differs), green (all match).
	"""

	file_items, unmatched = _group_file_rows(rows)
	mr_items = _material_request_items(material_request) if material_request else {}

	result = []

	for item_code, file_item in file_items.items():
		mr_item = mr_items.get(item_code)
		categories = [_pattern_category(file_item)]

		if material_request and not mr_item:
			categories.append(_category("not_in_mr"))
		elif mr_item:
			categories.append(
				_category("qty_matched")
				if _same(file_item["qty"], mr_item["qty"], 3)
				else _category(
					"qty_mismatch",
					_("File {0} / MR {1}").format(_number(file_item["qty"], 0), _number(mr_item["qty"], 0)),
				)
			)
			categories.append(
				_category("price_matched")
				if _same(file_item["rate"], mr_item["rate"], 2)
				else _category(
					"price_mismatch",
					_("File {0} / MR {1}").format(_number(file_item["rate"], 2), _number(mr_item["rate"], 2)),
				)
			)

		result.append(
			{
				"item_code": item_code,
				"item_name": file_item["item_name"],
				"tire_size": file_item["tire_size"],
				"pattern": file_item["pattern"],
				"file_qty": file_item["qty"],
				"mr_qty": mr_item and mr_item["qty"],
				"mr_item": mr_item and mr_item["mr_item"],
				"file_rate": file_item["rate"],
				"mr_rate": mr_item and mr_item["rate"],
				"file_rows": file_item["file_rows"],
				"manual": file_item["manual"],
				"pattern_score": file_item["pattern_score"],
				"categories": categories,
				"status": _status(categories, material_request),
			}
		)

	for item_code, mr_item in mr_items.items():
		if item_code in file_items:
			continue

		categories = [_category("not_in_file")]
		result.append(
			{
				"item_code": item_code,
				"item_name": mr_item["item_name"],
				"tire_size": frappe.db.get_value("Item", item_code, "tire_size"),
				"pattern": None,
				"file_qty": None,
				"mr_qty": mr_item["qty"],
				"mr_item": mr_item["mr_item"],
				"file_rate": None,
				"mr_rate": mr_item["rate"],
				"file_rows": [],
				"categories": categories,
				"status": RED,
			}
		)

	for file_item in unmatched:
		categories = [_category("no_item", file_item["tire_label"])]

		if material_request:
			categories.append(_category("not_in_mr"))

		result.append(
			{
				"item_code": None,
				"item_name": None,
				"tire_size": file_item["tire_size"],
				"tire_label": file_item["tire_label"],
				"pattern": file_item["pattern"],
				"file_qty": file_item["qty"],
				"mr_qty": None,
				"file_rate": file_item["rate"],
				"mr_rate": None,
				"file_rows": file_item["file_rows"],
				"categories": categories,
				"status": RED,
			}
		)

	return result
