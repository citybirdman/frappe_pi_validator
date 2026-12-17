# Copyright (c) 2026, Ahmed Zaytoon and contributors
# For license information, please see license.txt

"""
Whitelisted methods.

Desk page /app/pi-validator (login required):

    POST /api/method/frappe_pi_validator.api.extract_file
         file_url=/private/files/PI.pdf

Public web page /pi-validator (no login):

    POST /api/method/frappe_pi_validator.api.extract_public
         multipart form, field "file"

Evaluation (login required):

    POST /api/method/frappe_pi_validator.api.evaluate
         items=[...extracted items], material_request=MAT-MR-0001

    GET  /api/method/frappe_pi_validator.api.purchase_order_defaults
         item_code=I-0001, company=...

    POST /api/method/frappe_pi_validator.api.create_purchase_order
         items=[...], schedule_date=..., material_request=..., mr_items={item_code: row},
         supplier=..., company=..., currency=..., warehouse=...

Public limits (site_config.json, optional):

    "pi_validator_max_file_mb": 10        upload size limit
    "pi_validator_rate_limit": 30         extractions per IP per hour
"""

import json
import os
import tempfile

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, flt, getdate, nowdate

from frappe_pi_validator import image_reader, invoice_info, item_matching, ready_goods, ready_goods_reader

from frappe_pi_validator.extraction.services.table import brands
from frappe_pi_validator.pi_extractor import extract_document

PAGE = "pi-validator"
READY_GOODS_PAGE = "ready-goods"

ALLOWED_EXTENSIONS = {".pdf", ".xlsx", ".xlsm", ".xls"}
DEFAULT_MAX_FILE_MB = 10
DEFAULT_RATE_LIMIT = 30


def use_site_brands() -> None:
	"""
	Brands are only those of this site's Brand list (ERPNext "Brand"),
	shown as written there (or by base name: GOODRIDE for GOODRIDE-TH);
	other brands in a PI are left empty.
	"""

	names = []

	if frappe.db.exists("DocType", "Brand"):
		names = frappe.get_all("Brand", pluck="name", limit_page_length=0)

	brands.set_known_brands(names)


CLAUDE_SETTINGS = "KSA Customization Settings"


def claude_settings() -> dict:
	"""
	API key and model for Claude (reads PI images), from KSA
	Customization Settings (Anthropic API Key, Used Model); else
	site_config.json "anthropic_api_key" / "pi_validator_claude_model".
	"""

	api_key = model = None

	if frappe.db.exists("DocType", CLAUDE_SETTINGS):
		from frappe.utils.password import get_decrypted_password

		api_key = get_decrypted_password(CLAUDE_SETTINGS, CLAUDE_SETTINGS, "api_key", raise_exception=False)
		model = frappe.db.get_single_value(CLAUDE_SETTINGS, "used_model")

	return {
		"api_key": api_key or frappe.conf.get("anthropic_api_key"),
		"model": model or frappe.conf.get("pi_validator_claude_model"),
	}


def extract_with_site_brands(path: str, file_name: str) -> dict:
	use_site_brands()

	try:
		return extract_document(path, file_name, claude_settings())
	except image_reader.ImageReadError as error:
		frappe.throw(str(error), title=_("Image not read"))


def check_page_access(page: str = PAGE):
	"""Same roles as the page (PI Validator by default)."""

	if not frappe.get_doc("Page", page).is_permitted():
		frappe.throw(_("Not permitted"), frappe.PermissionError)


def get_file_path(file_url: str) -> tuple[str, str]:
	"""(absolute path, file name) of an uploaded File."""

	file_doc = frappe.get_doc("File", {"file_url": file_url})
	file_doc.check_permission("read")

	return file_doc.get_full_path(), file_doc.file_name


@frappe.whitelist()
def extract_file(file_url: str, include_result: bool = False, page: str = PAGE) -> dict:
	"""
	Extract an uploaded PI (PDF / XLSX / XLSM / XLS).

	Returns items, summary and unrecognized tables; the full engine
	output only with include_result=1. page: the calling page
	(pi-validator or ready-goods), for the access check.
	"""

	check_page_access(page if page in (PAGE, READY_GOODS_PAGE) else PAGE)

	path, file_name = get_file_path(file_url)

	data = extract_with_site_brands(path, file_name)
	data["file_url"] = file_url
	data["file_name"] = file_name

	# Supplier and invoice date as written in the PI (shown only).
	data["invoice"] = invoice_info.invoice_info(data["result"], data["items"])

	if not cint(include_result):
		data.pop("result", None)

	return data


READY_GOODS_CACHE = "pi_validator:ready_goods:{}"
READY_GOODS_TIMEOUT = 15 * 60


@frappe.whitelist(methods=["POST"])
def extract_ready_goods(file_url: str) -> dict:
	"""
	Ready Goods page: start reading the uploaded file (PDF / Excel /
	image) with Claude. Reading can take minutes (longer than a web
	request may run), so it runs as a background job; the page polls
	ready_goods_result(job_id).
	"""

	check_page_access(READY_GOODS_PAGE)

	path, file_name = get_file_path(file_url)
	job_id = frappe.generate_hash(length=12)

	_set_ready_goods_result(job_id, {"status": "running", "user": frappe.session.user})

	frappe.enqueue(
		"frappe_pi_validator.api.read_ready_goods",
		queue="long",
		timeout=READY_GOODS_TIMEOUT,
		job_id=f"ready_goods_{job_id}",
		job_id_key=job_id,
		path=path,
		file_name=file_name,
		file_url=file_url,
		user=frappe.session.user,
	)

	return {"job_id": job_id}


def _set_ready_goods_result(job_id: str, value: dict) -> None:
	frappe.cache.set_value(READY_GOODS_CACHE.format(job_id), value, expires_in_sec=60 * 60)


@frappe.whitelist()
def ready_goods_result(job_id: str) -> dict:
	"""{"status": "running"} / {"status": "done", "data": ...} / {"status": "error", "message": ...}"""

	check_page_access(READY_GOODS_PAGE)

	result = frappe.cache.get_value(READY_GOODS_CACHE.format(job_id), expires=True)

	if not result or result.get("user") != frappe.session.user:
		return {"status": "error", "message": _("The reading was not found. Upload the file again.")}

	return result


def read_ready_goods(job_id_key: str, path: str, file_name: str, file_url: str, user: str) -> None:
	"""Background job: Claude reads the file (ready_goods_reader)."""

	result = {"user": user}

	try:
		result.update(status="done", data=_read_ready_goods(path, file_name, file_url))
	except image_reader.ImageReadError as error:
		result.update(status="error", message=str(error))
	except Exception:
		frappe.log_error(title="Ready Goods reading failed", message=frappe.get_traceback())
		result.update(status="error", message=_("The file could not be read. Check the Error Log."))

	_set_ready_goods_result(job_id_key, result)


def _read_ready_goods(path: str, file_name: str, file_url: str) -> dict:
	"""
	The file's open quantities per tire, read by Claude; the supplier
	named in the file is matched to the Supplier list (invoice.supplier,
	as on the PI Validator).
	"""

	use_site_brands()

	data = ready_goods_reader.read_document(path, file_name, **claude_settings())
	data["file_url"] = file_url
	data["file_name"] = file_name

	name = data.pop("supplier_name", None)
	supplier = None

	if name:
		brands = {str(item["brand"]).upper() for item in data["items"] if item.get("brand")}
		match = invoice_info.match_supplier(name, brands)
		supplier = {
			"name": name,
			"matched": bool(match),
			"company": match and match["company"],
			"supplier": match and match["supplier"],
		}

	data["invoice"] = {"supplier": supplier}

	return data


def _parse_items(items) -> list[dict]:
	if isinstance(items, str):
		items = json.loads(items)

	return [dict(item) for item in items or []]


@frappe.whitelist()
def evaluate(items, material_request: str | None = None) -> dict:
	"""
	Match the extracted items to Item codes and compare them with a
	Material Request (optional).

	Returns items (with item_code), comparison rows and default_supplier
	(the supplier the Purchase Order will use).
	"""

	check_page_access()

	rows = item_matching.evaluate_items(_parse_items(items))
	first_item_code = next((row["item_code"] for row in rows if row.get("item_code")), None)

	return {
		"items": rows,
		"comparison": item_matching.compare(rows, material_request or None),
		"default_supplier": purchase_order_defaults(first_item_code)["supplier"] if first_item_code else None,
	}


@frappe.whitelist()
def evaluate_ready_goods(items, supplier: str | None = None) -> dict:
	"""
	Ready Goods page: match the extracted items to Item codes and
	compare their quantities with the supplier's pending Purchase Order
	quantities (optional; ready_goods.compare_quantities).
	"""

	check_page_access(READY_GOODS_PAGE)

	rows = item_matching.evaluate_items(_parse_items(items))

	return {
		"items": rows,
		"comparison": ready_goods.compare(rows, supplier or None),
	}


@frappe.whitelist()
def purchase_order_defaults(item_code: str | None = None, company: str | None = None) -> dict:
	"""
	supplier:  first supplier of the item (Item > Supplier Items)
	warehouse: the company's Default Container Yard Warehouse
	"""

	check_page_access()

	company = company or frappe.defaults.get_user_default("Company")

	return {
		"company": company,
		"supplier": item_code
		and frappe.db.get_value(
			"Item Supplier",
			{"parent": item_code, "parenttype": "Item", "parentfield": "supplier_items"},
			"supplier",
			order_by="idx asc",
		),
		"warehouse": company and frappe.db.get_value("Company", company, "default_container_yard_warehouse"),
	}


@frappe.whitelist(methods=["POST"])
def create_purchase_order(
	items,
	schedule_date: str,
	supplier: str | None = None,
	company: str | None = None,
	currency: str | None = None,
	warehouse: str | None = None,
	material_request: str | None = None,
	mr_items=None,
) -> str:
	"""
	Draft Purchase Order from the file data (quantities and prices).
	Item codes are evaluated again; every row needs one.

	Every row is linked to the chosen Material Request, and to its
	Material Request Item row (mr_items: {item_code: row name}, from
	the matching table) when the item is in it.

	Supplier and warehouse default to purchase_order_defaults().
	"""

	check_page_access()
	frappe.has_permission("Purchase Order", "create", throw=True)

	rows = item_matching.evaluate_items(_parse_items(items))

	if not rows:
		frappe.throw(_("There are no items to order."))

	missing = [row.get("tire_label") or _("(no size)") for row in rows if not row.get("item_code")]

	if missing:
		frappe.throw(
			"<br>".join(_("Tire {0} doesn't have an item code").format(frappe.bold(label)) for label in missing),
			title=_("Missing Item Codes"),
		)

	defaults = purchase_order_defaults(rows[0]["item_code"], company)
	company = defaults["company"]
	supplier = supplier or defaults["supplier"]
	warehouse = warehouse or defaults["warehouse"]

	if not supplier:
		frappe.throw(
			_("Item {0} has no supplier. Choose a supplier.").format(frappe.bold(rows[0]["item_code"]))
		)

	if isinstance(mr_items, str):
		mr_items = json.loads(mr_items)

	mr_items = (mr_items or {}) if material_request else {}

	schedule_date = getdate(schedule_date)

	if schedule_date < getdate(nowdate()):
		frappe.throw(_("Required By date cannot be before today."))

	po = frappe.new_doc("Purchase Order")
	po.supplier = supplier
	po.company = company
	po.transaction_date = nowdate()
	po.schedule_date = schedule_date
	po.set_warehouse = warehouse

	if currency:
		po.currency = currency

		company_currency = frappe.get_cached_value("Company", company, "default_currency")

		if currency != company_currency:
			from erpnext.setup.utils import get_exchange_rate

			po.conversion_rate = get_exchange_rate(currency, company_currency, po.transaction_date)

	for row in rows:
		qty = flt(row.get("quantity"))
		rate = row.get("unit_price")

		if rate is None and qty:
			rate = flt(row.get("amount")) / qty

		if qty <= 0:
			frappe.throw(_("Tire size {0} has no quantity.").format(frappe.bold(row.get("size"))))

		po.append(
			"items",
			{
				"item_code": row["item_code"],
				"qty": qty,
				"rate": flt(rate),
				"schedule_date": schedule_date,
				"warehouse": warehouse,
				"material_request": material_request or None,
				"material_request_item": mr_items.get(row["item_code"]),
			},
		)

	po.set_missing_values()
	po.insert()

	return po.name


def _public_rate_limit() -> int:
	return cint(frappe.conf.get("pi_validator_rate_limit")) or DEFAULT_RATE_LIMIT


def max_file_mb() -> int:
	return cint(frappe.conf.get("pi_validator_max_file_mb")) or DEFAULT_MAX_FILE_MB


@rate_limit(limit=_public_rate_limit, seconds=60 * 60, methods=["POST"])
def extract_upload(upload) -> dict:
	"""
	Extract a PI uploaded to the public page (no login).

	upload: werkzeug FileStorage from frappe.request.files. The file is
	processed in a temporary file and deleted; nothing is stored.
	Raises frappe.ValidationError with a user-facing message.
	"""

	if not upload or not upload.filename:
		frappe.throw(_("Choose a PI file to upload."))

	file_name = os.path.basename(upload.filename)
	extension = os.path.splitext(file_name)[1].lower()

	if extension not in ALLOWED_EXTENSIONS:
		frappe.throw(_("Only PDF, XLSX, XLSM and XLS files are supported."))

	limit_mb = max_file_mb()
	content = upload.stream.read(limit_mb * 1024 * 1024 + 1)

	if len(content) > limit_mb * 1024 * 1024:
		frappe.throw(_("The file is larger than {0} MB.").format(limit_mb))

	if not content:
		frappe.throw(_("The file is empty."))

	with tempfile.NamedTemporaryFile(suffix=extension, delete=False) as temp_file:
		temp_file.write(content)
		temp_path = temp_file.name

	try:
		data = extract_with_site_brands(temp_path, file_name)
	except Exception:
		frappe.log_error(title=_("Public PI extraction failed"), message=frappe.get_traceback())
		frappe.throw(_("The file could not be read. Check that it is a valid PI document."))
	finally:
		os.remove(temp_path)

	data.pop("result", None)
	data["file_name"] = file_name

	return data


@frappe.whitelist(allow_guest=True, methods=["POST"])
def extract_public() -> dict:
	"""Guest endpoint of the public /pi-validator page."""

	return extract_upload(frappe.request.files.get("file"))
