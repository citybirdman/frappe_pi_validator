"""
Supplier name and invoice date read from the PI text (no AI).

Supplier: the seller's name is read from the lines before the items
table (see recognize_seller), then compared with the company part of
each Supplier ("COMPANY | BRAND"), ignoring spaces, punctuation and
legal suffixes; 85% or more counts as matched.

Buyer lines and buyer names are left out: this site's Companies, plus
site_config.json

    "pi_validator_buyer_names": ["ARABIAN TIRES", "LANA ALMOSTAQBAL"]

When the company has several Supplier records (one per brand), the
one whose brand is in the items is shown.

Buyer: the name after a buyer label before the items table (TO:,
MESSRS, SOLD TO, THE BUYER, Party B, ...; or on the line next to an
empty label), compared with this site's Companies (85% or more is
matched), ignoring EST / FOR TRADING / LLC.

Invoice date: the value after a DATE label ("DATE OF ISSUE", "DATE:",
...), in any of the formats the suppliers use:

    MAY. 28 .2026    23RD,JUN. 2026    22/04/2025    2026/5/21
    January 29, 2026    Sept,12,2026    9-Apr-19    2026-07-27 00:00:00
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

import frappe
from dateutil import parser as date_parser
from rapidfuzz import fuzz

SUPPLIER_THRESHOLD = 90

# Lines naming the buyer, not the seller.
BUYER_LINE = re.compile(
	r"(^|\b)(TO|MESSRS|SOLD\s+TO|INVOICE\s+TO|BUYER|THE\s+BUYER|PARTY\s+B|CONSIGNEE|NOTIFY)\b\s*\.*\s*[:：|]",
	re.IGNORECASE,
)

# Lines naming the seller.
SELLER_LINE = re.compile(
	r"\b(FACTORY\s+NAME|THE\s+SELLER|SELLER|PARTY\s+A|EXPORTER|SHIPPER)\b\s*[:：|)]",
	re.IGNORECASE,
)

# Bank details (after the table): the account holder is the seller.
BENEFICIARY_LINE = re.compile(r"\bBENEFICIARY\b(?!\s+(ADDRESS|BANK))\s*(NAME)?\s*[:：|]", re.IGNORECASE)

# Start of the items table: its header row, or the first tire size.
TABLE_HEADER_WORDS = re.compile(
	r"\b(SIZE|SIE|SPECIFICATION|PATTERN|Q['`]?TY|QUANTITY|UNIT\s+PRICE|PRICE|AMOUNT|L\.?I\.?)\b",
	re.IGNORECASE,
)
TIRE_SIZE = re.compile(r"\b\d{1,3}(?:[./X]\d{1,2}(?:\.\d{1,2})?)?\s*Z?R\s*\d{2}(?:\.5)?\b", re.IGNORECASE)

# End of a company name: SAILUN GROUP(HONGKONG)CO., LIMITED
LEGAL_SUFFIX = re.compile(
	r"\b(CO\s*[.,]*\s*(LTD|LIMITED)\b\.?|COMPANY\s+LIMITED|LIMITED|LTD\b\.?|CORPORATION|CORP\b\.?|INC\b\.?|L\.?L\.?C\b\.?|GMBH|PLC|ESTABLISHMENT|EST\b\.?|CO\b\.)",
	re.IGNORECASE,
)

# Supplier name similarity (%) to count as the same company.
NAME_THRESHOLD = 85

# Words dropped before comparing company names. GROUP and LLC are kept:
# ZHONGCE RUBBER GROUP and ZHONGCE RUBBER (THAILAND) are different suppliers.
COMPANY_SUFFIX = re.compile(r"\b(CO|COMPANY|LTD|LIMITED|CORP|CORPORATION|INC|PLC)\b")

DATE_LABEL = re.compile(
	r"\b(?P<label>DATE\s+OF\s+ISSUE|INVOICE\s+DATE|ISSUE\s+DATE|PI\s+DATE|PO\s+DATE|DATE)\b\s*[.:：]*\s*\|?\s*",
	re.IGNORECASE,
)
OTHER_DATES = re.compile(r"\b(SHIPPING|SHIPMENT|DELIVERY|DUE|EXPIRY|EXPIRE|B/?L|LOADING)\s+DATE", re.IGNORECASE)

# A date inside other text: 9-Apr-19, 27/04/2026, 2026/5/21
DATE_TOKEN = re.compile(
	r"\b(\d{1,2}[-/ ][A-Za-z]{3,9}[-/ ]\d{2,4}|\d{1,2}/\d{1,2}/\d{2,4}|\d{4}[-/.]\d{1,2}[-/.]\d{1,2})\b"
)

# Label priority (lower wins)
LABEL_RANK = {"DATE OF ISSUE": 0, "INVOICE DATE": 0, "ISSUE DATE": 0, "PI DATE": 0, "DATE": 1, "PO DATE": 2}


def document_lines(result: dict) -> list[str]:
	"""Text lines of the engine result: PDF pages, then sheet rows."""

	lines = []

	for page in result.get("pages") or []:
		lines += (page.get("text") or "").splitlines()

	for sheet in result.get("sheets") or []:
		for row in sheet.get("rows") or []:
			cells = [str(cell).strip() for cell in row if cell not in (None, "") and str(cell).strip()]

			if cells:
				lines.append(" | ".join(cells))

	if not lines:
		lines = (result.get("text") or "").splitlines()

	return [line.strip() for line in lines if line and line.strip()]


# Supplier


def _company_key(value: str) -> str:
	text = re.sub(r"[^A-Z0-9]+", " ", str(value).upper()).replace("TYRE", "TIRE")
	text = COMPANY_SUFFIX.sub(" ", text)

	return re.sub(r"\s+", " ", text).strip()


def _company_score(company_key: str, line_key: str) -> float:
	if not company_key or not line_key:
		return 0.0

	if len(line_key) <= len(company_key):
		return fuzz.ratio(company_key, line_key)

	return fuzz.partial_ratio(company_key, line_key)


def _suppliers() -> dict[str, list[dict]]:
	"""Supplier records by company key."""

	by_company: dict[str, list[dict]] = {}

	for supplier in frappe.get_all(
		"Supplier",
		filters={"disabled": 0},
		fields=["name", "supplier_name"],
		limit_page_length=0,
	):
		company, _sep, brand = (supplier.supplier_name or supplier.name).partition(" | ")
		by_company.setdefault(_company_key(company), []).append(
			{"name": supplier.name, "company": company.strip(), "brand": brand.strip()}
		)

	return by_company


def _buyer_keys() -> list[str]:
	names = frappe.get_all("Company", pluck="company_name")
	names += frappe.conf.get("pi_validator_buyer_names") or []

	return [key for key in (_company_key(name) for name in names) if key]


def _is_buyer(line_key: str, buyer_keys: list[str]) -> bool:
	return any(_company_score(key, line_key) >= SUPPLIER_THRESHOLD for key in buyer_keys)


def table_start(lines: list[str]) -> int:
	"""Index of the first line of the items table (len(lines) if none)."""

	for index, line in enumerate(lines):
		headers = {re.sub(r"\W", "", word.upper()) for word in TABLE_HEADER_WORDS.findall(line)}

		if len(headers) >= 3 or TIRE_SIZE.search(line):
			return index

	return len(lines)


def _label_value(line: str, match: re.Match) -> str:
	"""Text after a label, up to the next cell."""

	value = line[match.end() :].strip(" :：|")

	return value.split("|")[0].strip()


def _company_name(line: str) -> str | None:
	"""The company name in a line: the cell ending with a legal suffix."""

	for cell in line.split("|"):
		end = LEGAL_SUFFIX.search(cell)

		if end:
			name = cell[: end.end()].strip(" :：,")

			if len(_company_key(name)) >= 3:
				return name

	return None


def recognize_seller(lines: list[str]) -> tuple[str, str] | None:
	"""
	(seller name as written in the PI, its line), from the lines before
	the items table:

	    1. a seller label: FACTORY NAME | X, THE SELLER: X, Party A | X
	    2. the first company name (ends with Co., Ltd, Limited, Corp...)
	       that is not the buyer
	    3. the bank Beneficiary (after the table), when the name above
	       the table is only a logo (Nexen)
	"""

	buyers = _buyer_keys()
	header = lines[: table_start(lines)]

	def usable(name: str | None) -> bool:
		key = _company_key(name or "")
		return bool(key) and not _is_buyer(key, buyers)

	for line in header:
		match = SELLER_LINE.search(line)
		name = match and _label_value(line, match)
		name = name and (_company_name(name) or name)

		if usable(name):
			return name, line

	for line in header:
		if BUYER_LINE.search(line) or re.search(r"\bBANK\b", line, re.IGNORECASE):
			continue

		name = _company_name(line)

		if usable(name):
			return name, line

	for line in lines:
		match = BENEFICIARY_LINE.search(line)

		if match and usable(_label_value(line, match)):
			return _label_value(line, match), line

	return None


def _compact(value: str) -> str:
	return _company_key(value).replace(" ", "")


def _name_score(a: str, b: str) -> float:
	"""SAILUN GROUP(HONGKONG)CO., LIMITED == Sailun Group (Hong Kong) Co. Ltd."""

	if not a or not b:
		return 0.0

	return max(fuzz.ratio(_compact(a), _compact(b)), fuzz.token_sort_ratio(_company_key(a), _company_key(b)))


def match_supplier(name: str, brands: set[str]) -> dict | None:
	"""Supplier records of the company best matching the name (>= NAME_THRESHOLD)."""

	by_company = _suppliers()
	best_key, best_score = None, 0.0

	for company_key, records in by_company.items():
		score = _name_score(name, records[0]["company"])

		if score > best_score:
			best_key, best_score = company_key, score

	if best_score < NAME_THRESHOLD:
		return None

	records = by_company[best_key]
	branded = [r for r in records if any(b in r["brand"].upper() for b in brands)]
	chosen = branded[0] if branded else (records[0] if len(records) == 1 else None)

	return {
		"company": records[0]["company"],
		"supplier": chosen and chosen["name"],
		"score": round(best_score, 1),
	}


def detect_supplier(lines: list[str], brands: list[str] | None = None) -> dict | None:
	"""
	{"name": seller as written in the PI, "matched": in the Supplier
	list or not, "company" / "supplier" / "score": the match} or None
	when no seller name is found.

	The Supplier record is None when the company has several (one per
	brand) and no item brand decides.
	"""

	found = recognize_seller(lines)

	if not found:
		return None

	name, line = found
	match = match_supplier(name, {str(b).strip().upper() for b in brands or [] if b})

	return {
		"name": name,
		"line": line,
		"matched": bool(match),
		"company": match and match["company"],
		"supplier": match and match["supplier"],
		"score": match and match["score"],
	}


# Buyer

# Words that are not part of the buyer's own name.
BUYER_NOISE = re.compile(r"\b(EST|ESTABLISHMENT|FOR|TRADING|LLC|L L C|CO|COMPANY|LTD|LIMITED)\b")

# Where a buyer name without a legal suffix ends.
BUYER_NAME_END = re.compile(
	r"\s{2,}|\b(NO|INVOICE|CONTRACT|PFI|PI|DATE|KILO|P\s*\.?\s*O\s*\.?\s*BOX|ADD|ADDRESS|TEL|REVIEW)\b",
	re.IGNORECASE,
)


def _buyer_name(text: str) -> str | None:
	text = text.strip(" :：|.")

	if not text:
		return None

	name = _company_name(text) or BUYER_NAME_END.split(text)[0].strip(" :：|.,-")

	return name if len(_company_key(name)) >= 3 else None


def recognize_buyer(lines: list[str]) -> str | None:
	"""Buyer name as written in the PI (before the items table)."""

	header = lines[: table_start(lines)]

	for index, line in enumerate(header):
		match = BUYER_LINE.search(line)

		if not match:
			continue

		name = _buyer_name(_label_value(line, match))

		if name:
			return name

		# Empty label: the name is on the line before or after it.
		for near in (index + 1, index - 1, index + 2):
			if 0 <= near < len(header) and not BUYER_LINE.search(header[near]):
				name = _company_name(header[near])

				if name:
					return name

	return None


def _buyer_compact(value: str) -> str:
	return BUYER_NOISE.sub(" ", _company_key(value)).replace(" ", "")


def detect_buyer(lines: list[str]) -> dict | None:
	"""{"name": as in the PI, "matched": is one of this site's Companies, "company"} or None."""

	name = recognize_buyer(lines)

	if not name:
		return None

	best, best_score = None, 0.0

	for company in frappe.get_all("Company", pluck="name"):
		a, b = _buyer_compact(name), _buyer_compact(company)
		score = fuzz.ratio(a, b) if a and b else 0.0

		if score > best_score:
			best, best_score = company, score

	matched = best_score >= NAME_THRESHOLD

	return {"name": name, "matched": matched, "company": best if matched else None}


# Invoice date


def _parse_date(text: str) -> date | None:
	text = text.strip()

	if not text:
		return None

	# 2026-07-27 00:00:00 (Excel date cells), 2026/04/03, 2026.4.3
	match = re.match(r"(\d{4})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})\b", text)

	if match:
		try:
			return date(*map(int, match.groups()))
		except ValueError:
			return None

	# Keep the date part only: up to the next cell or label.
	text = re.split(r"\s*\|\s*|\s{2,}|\b(?:ORDER|CONTRACT|INVOICE|PO|NO)\b", text, flags=re.IGNORECASE)[0]
	text = re.sub(r"(\d)(ST|ND|RD|TH)\b", r"\1", text, flags=re.IGNORECASE)
	text = re.sub(r"\bSEPT\b", "SEP", text, flags=re.IGNORECASE)
	text = re.sub(r"[.,]", " ", text)
	text = re.sub(r"\s+", " ", text).strip()

	if not re.search(r"\d", text) or len(text) > 25:
		return None

	try:
		parsed = date_parser.parse(text, dayfirst=True, default=datetime(1900, 1, 1))
	except (ValueError, OverflowError):
		return None

	if parsed.year < 2000 or parsed.year > 2100:
		return None

	return parsed.date()


def detect_invoice_date(lines: list[str]) -> str | None:
	"""ISO date of the invoice, or None."""

	found = []

	for index, line in enumerate(lines):
		if OTHER_DATES.search(line):
			continue

		for match in DATE_LABEL.finditer(line):
			label = re.sub(r"\s+", " ", match.group("label").upper())
			value = _parse_date(line[match.end() :])

			# "Date :" at the end of a line, the date on the next one
			if value is None and not line[match.end() :].strip() and index + 1 < len(lines):
				token = DATE_TOKEN.search(lines[index + 1])
				value = token and _parse_date(token.group(0))

			if value:
				found.append((LABEL_RANK.get(label, 1), index, value))

	if not found:
		return None

	return min(found)[2].isoformat()


def invoice_info(result: dict[str, Any], items: list[dict]) -> dict:
	lines = document_lines(result)

	return {
		"supplier": detect_supplier(lines, [item.get("brand") for item in items]),
		"buyer": detect_buyer(lines),
		"invoice_date": detect_invoice_date(lines),
	}
