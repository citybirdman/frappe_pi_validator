// Copyright (c) 2026, Ahmed Zaytoon and contributors
// For license information, please see license.txt

frappe.pages["pi-validator"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("PI Validator"),
		single_column: true,
	});

	new PIValidator(page);
};

const ITEM_COLUMNS = [
	["source", __("Source")],
	["item_code", __("Matched Item Code")],
	["item_no", __("Item No / Code")],
	["brand", __("Brand")],
	["size", __("Size")],
	["pattern", __("Pattern")],
	["load_index", __("Load Index")],
	["speed_rating", __("Speed Rating")],
	["pr", __("PR")],
	["sidewall", __("Sidewall")],
	["description", __("Description")],
	["quantity", __("Quantity"), "number"],
	["unit", __("Unit")],
	["unit_price", __("Unit Price"), "number"],
	["amount", __("Amount"), "number"],
	["currency", __("Currency")],
	["qty_in_40hq", __("Qty / 40HQ"), "number"],
];

// [field, label, type, precision]
const COMPARISON_COLUMNS = [
	["item_code", __("Item Code")],
	["tire_size", __("Tire Size")],
	["file_qty", __("Qty (File)"), "number", 0],
	["mr_qty", __("Qty (MR)"), "number", 0],
	["file_rate", __("Price (File)"), "number", 2],
	["mr_rate", __("Price (MR)"), "number", 2],
	["categories", __("Matching")],
];

const STATUS_COLORS = {
	green: "var(--green-100, #d8f5e1)",
	orange: "var(--orange-100, #fde8d0)",
	red: "var(--red-100, #fbd9d9)",
};

class PIValidator {
	constructor(page) {
		this.page = page;
		this.data = null;
		this.comparison = [];

		this.page.add_button(__("Upload PI"), () => this.upload(), { icon: "upload" });
		this.page.add_button(__("Refresh"), () => this.refresh(), { icon: "refresh" });
		this.page.set_primary_action(__("Create Purchase Order"), () => this.create_purchase_order());
		this.page.add_menu_item(__("Download CSV"), () => this.download());

		this.material_request_field = this.page.add_field({
			fieldtype: "Link",
			fieldname: "material_request",
			label: __("Material Request"),
			options: "Material Request",
			get_query: () => ({ filters: { docstatus: 1 } }),
			change: () => {
				const value = this.material_request_field.get_value() || null;

				if (value !== this.material_request) {
					this.material_request = value;
					this.evaluate();
				}
			},
		});
		this.material_request = null;

		this.$body = $(`<div class="pi-validator"></div>`).appendTo(this.page.main);
		this.render_empty();
	}

	upload() {
		new frappe.ui.FileUploader({
			allow_multiple: false,
			make_attachments_public: false,
			restrictions: {
				allowed_file_types: [".pdf", ".xlsx", ".xlsm", ".xls", ".png", ".jpg", ".jpeg", ".gif", ".webp"],
			},
			on_success: (file_doc) => this.extract(file_doc.file_url),
		});
	}

	extract(file_url) {
		frappe
			.call({
				method: "frappe_pi_validator.api.extract_file",
				args: { file_url },
				freeze: true,
				freeze_message: __("Extracting PI <br> This might take a minute..."),
			})
			.then((r) => {
				this.data = r.message;
				this.comparison = [];
				this.evaluate();
			});
	}

	refresh() {
		if (!this.data) {
			frappe.msgprint(__("Upload a PI first."));
			return;
		}

		this.material_request = this.material_request_field.get_value() || null;
		this.evaluate();
	}

	evaluate() {
		if (!this.data) {
			return;
		}

		return frappe
			.call({
				method: "frappe_pi_validator.api.evaluate",
				args: {
					items: this.data.items,
					material_request: this.material_request,
				},
				freeze: true,
				freeze_message: __("Matching items..."),
			})
			.then((r) => {
				this.data.items = r.message.items;
				this.comparison = r.message.comparison;
				this.default_supplier = r.message.default_supplier;
				this.render();
			});
	}

	create_purchase_order() {
		if (!this.data || !this.data.items.length) {
			frappe.msgprint(__("Upload a PI with items first."));
			return;
		}

		const missing = this.data.items.filter((item) => !item.item_code);

		if (missing.length) {
			frappe.throw(
				missing
					.map((item) =>
						__("Tire {0} doesn't have an item code", [
							`<b>${frappe.utils.escape_html(item.tire_label || __("(no size)"))}</b>`,
						])
					)
					.join("<br>")
			);
		}

		const currencies = (this.data.summary.currency || "").split(", ").filter(Boolean);

		// Material Request Item row of each item (hidden in the matching table).
		const mr_items = {};

		for (const row of this.comparison) {
			if (row.item_code && row.mr_item) {
				mr_items[row.item_code] = row.mr_item;
			}
		}

		const make = () =>
			// Supplier, company and warehouse are the server defaults
			// (purchase_order_defaults); Required By is today.
			frappe
				.call({
					method: "frappe_pi_validator.api.create_purchase_order",
					args: {
						items: this.data.items,
						schedule_date: frappe.datetime.get_today(),
						currency: currencies.length === 1 ? currencies[0] : null,
						material_request: this.material_request,
						mr_items,
					},
					freeze: true,
					freeze_message: __("Creating Purchase Order..."),
				})
				.then((r) => {
					frappe.show_alert({
						message: __("Purchase Order {0} created", [r.message]),
						indicator: "green",
					});
					frappe.set_route("Form", "Purchase Order", r.message);
				});

		const mismatched = this.comparison.filter((row) => ["orange", "red"].includes(row.status));

		if (!mismatched.length) {
			make();
			return;
		}

		frappe.confirm(this.mismatch_html(mismatched), make);
	}

	mismatch_html(rows) {
		// Confirmation text: the mismatched rows with all their categories.
		const esc = frappe.utils.escape_html;
		const problems = (row) => row.categories.filter((c) => ["orange", "red"].includes(c.color));

		return `
			<p>${__("{0} item(s) do not match the Material Request {1}:", [
				rows.length,
				`<b>${esc(this.material_request || "")}</b>`,
			])}</p>
			<div style="max-height: 50vh; overflow: auto;">
				<table class="table table-bordered table-condensed" style="font-size: 12px; margin: 0;">
					<thead>
						<tr><th>${__("Item Code")}</th><th>${__("Tire Size")}</th><th>${__("Mismatch")}</th></tr>
					</thead>
					<tbody>
						${rows
							.map(
								(row) => `<tr style="background: ${STATUS_COLORS[row.status]};">
									<td>${esc(row.item_code || "—")}</td>
									<td>${esc(row.tire_size || "")}</td>
									<td>${this.badges_html(problems(row))}</td>
								</tr>`
							)
							.join("")}
					</tbody>
				</table>
			</div>
			<p style="margin-top: 12px;">${__(
				"The Purchase Order uses the file's quantities and prices. Create it anyway?"
			)}</p>`;
	}

	render_empty() {
		this.$body.html(`
			<div class="text-muted text-center" style="padding: 60px 0;">
				${__("Upload a proforma invoice (PDF, XLSX, XLSM, XLS or an image) to extract its items.")}
			</div>
		`);
	}

	render() {
		const { summary, items, raw_tables, file_name } = this.data;
		const invoice = this.data.invoice || {};
		const esc = frappe.utils.escape_html;

		const stat = (label, value) => `
			<div class="col-sm-3" style="margin-bottom: 12px;">
				<div class="text-muted small">${label}</div>
				<div class="h5" style="margin: 4px 0 0;">${esc(String(value ?? ""))}</div>
			</div>`;

		let html = `
			<div class="frappe-card" style="padding: 16px; margin-bottom: 16px;">
				<div class="h6" style="margin-bottom: 12px;">${esc(file_name)}</div>
				<div class="row">
					${stat(__("Items"), summary.item_count)}
					${stat(__("Total Quantity"), format_number(summary.total_quantity, null, 0))}
					${stat(__("Total Amount"), `${format_number(summary.total_amount, null, 2)} ${summary.currency || ""}`)}
					${stat(__("Document Type"), summary.document_type)}
				</div>
				<div class="row">
					${this.supplier_html()}
					${this.buyer_html()}
					${stat(
						__("Invoice Date"),
						invoice.invoice_date ? frappe.datetime.str_to_user(invoice.invoice_date) : __("Not found")
					)}
				</div>
				${
					summary.warnings && summary.warnings.length
						? `<div class="text-warning small">${summary.warnings.map(esc).join("<br>")}</div>`
						: ""
				}
			</div>`;

		html += this.section_html(
			this.material_request
				? __("Matching with {0}", [esc(this.material_request)])
				: __("Matching Items"),
			this.comparison_html()
		);

		html += this.section_html(__("Extracted Data (Reference)"), this.reference_html(items, raw_tables));

		this.$body.html(html);
		this.make_item_code_controls();

		this.$body.find(".pi-category").on("click", (e) => {
			const key = $(e.currentTarget).data("key") || null;
			this.category_filter = this.category_filter === key ? null : key;
			this.render();
		});
	}

	make_item_code_controls() {
		// Item code of a matching row can be changed (or set when none
		// was found); it applies to all the file rows behind it.
		this.$body.find(".pi-item-code").each((_, cell) => {
			const row = this.comparison[$(cell).data("row")];

			const control = frappe.ui.form.make_control({
				parent: $(cell).find(".pi-item-code-input"),
				df: {
					fieldtype: "Link",
					fieldname: "item_code",
					options: "Item",
					placeholder: __("Choose Item"),
					get_query: () => ({ filters: { disabled: 0, has_variants: 0 } }),
					change: () => this.set_item_code(row, control.get_value()),
				},
				render_input: true,
				only_input: true,
			});

			control.set_value(row.item_code || "");
		});
	}

	set_item_code(row, item_code) {
		item_code = item_code || null;

		if (item_code === (row.item_code || null)) {
			return;
		}

		// Cleared: back to the suggested item code.
		for (const index of row.file_rows) {
			if (item_code) {
				this.data.items[index].manual_item_code = item_code;
			} else {
				delete this.data.items[index].manual_item_code;
			}
		}

		this.evaluate();
	}

	supplier_html() {
		// Seller as written in the PI, with a badge: in the Supplier list
		// or not. No name in the PI: the first item's supplier (the one
		// the Purchase Order uses).
		const esc = frappe.utils.escape_html;
		const detected = (this.data.invoice || {}).supplier;

		let value = esc(__("Not found"));
		let source = "";

		if (detected) {
			value = `${esc(detected.name)} ${this.match_badge(detected.matched, detected.supplier || detected.company)}`;
		} else if (this.default_supplier) {
			value = esc(this.default_supplier);
			source = __("Not found in the invoice: first item's supplier");
		}

		return `
			<div class="col-sm-5" style="margin-bottom: 12px;">
				<div class="text-muted small">${__("Supplier")}</div>
				<div class="h5" style="margin: 4px 0 0;">${value}</div>
				${source ? `<div class="text-muted small">${source}</div>` : ""}
			</div>`;
	}

	buyer_html() {
		// Buyer as written in the PI; matched = one of this site's Companies.
		const esc = frappe.utils.escape_html;
		const detected = (this.data.invoice || {}).buyer;

		const value = detected
			? `${esc(detected.name)} ${this.match_badge(detected.matched, detected.company)}`
			: esc(__("Not found"));

		return `
			<div class="col-sm-4" style="margin-bottom: 12px;">
				<div class="text-muted small">${__("Buyer")}</div>
				<div class="h5" style="margin: 4px 0 0;">${value}</div>
			</div>`;
	}

	match_badge(matched, title) {
		const esc = frappe.utils.escape_html;

		return matched
			? `<span class="indicator-pill green" title="${esc(title || "")}">${__("Matched")}</span>`
			: `<span class="indicator-pill red">${__("Not Matched")}</span>`;
	}

	section_html(title, content) {
		return `
			<div class="frappe-card" style="padding: 16px; margin-bottom: 16px;">
				<div class="h6" style="margin-bottom: 12px;">${title}</div>
				${content}
			</div>`;
	}

	comparison_html() {
		if (!this.comparison.length) {
			return `<div class="text-muted">${__("No items to match.")}</div>`;
		}

		let html = "";

		if (!this.material_request) {
			html += `<div class="text-muted small" style="margin-bottom: 8px;">
				${__("Choose a Material Request to compare quantities and prices.")}
			</div>`;
		}

		html += this.categories_html();

		// Rows of the chosen category (all when none), keeping their
		// index in this.comparison for the item code controls.
		const rows = this.comparison
			.map((row, index) => ({ row, index }))
			.filter(
				({ row }) =>
					!this.category_filter || row.categories.some((c) => c.key === this.category_filter)
			);

		const item_code_cell = (row, index) => {
			if (!row.file_rows || !row.file_rows.length) {
				return row.item_code;
			}

			const manual = row.manual ? `<div class="text-muted small">${__("Chosen manually")}</div>` : "";

			return {
				html: `<div class="pi-item-code" data-row="${index}" style="min-width: 200px;">
					<div class="pi-item-code-input"></div>${manual}
				</div>`,
			};
		};

		html += this.table_html(
			COMPARISON_COLUMNS.map(([, label]) => label),
			rows.map(({ row, index }) =>
				COMPARISON_COLUMNS.map(([field, , type, precision]) =>
					field === "item_code"
						? item_code_cell(row, index)
						: field === "categories"
						? { html: this.badges_html(row.categories) }
						: type === "number" && row[field] != null
						? format_number(row[field], null, precision)
						: row[field]
				)
			),
			COMPARISON_COLUMNS.map(([, , type]) => type),
			rows.map(({ row }) => STATUS_COLORS[row.status])
		);

		return html;
	}

	categories_html() {
		// Count of rows per category; click one to show only its rows.
		const esc = frappe.utils.escape_html;
		const counts = {};

		for (const row of this.comparison) {
			for (const category of row.categories) {
				counts[category.key] = counts[category.key] || { ...category, count: 0 };
				counts[category.key].count += 1;
			}
		}

		if (this.category_filter && !counts[this.category_filter]) {
			this.category_filter = null;
		}

		const chip = (key, label, color, count) => {
			const active = (this.category_filter || null) === key;
			return `<span class="indicator-pill ${color} pi-category" data-key="${key || ""}"
				style="cursor: pointer; ${active ? "outline: 2px solid var(--text-color); outline-offset: 1px;" : "opacity: 0.85;"}">
				${esc(label)}: ${count}
			</span>`;
		};

		return `
			<div style="display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px;">
				${chip(null, __("All"), "gray", this.comparison.length)}
				${Object.entries(counts)
					.map(([key, c]) => chip(key, c.label, c.color, c.count))
					.join("")}
			</div>`;
	}

	badges_html(categories) {
		// Every category of the row, with its details (File x / MR y).
		const esc = frappe.utils.escape_html;

		return `<div style="display: flex; flex-wrap: wrap; gap: 4px;">
			${categories
				.map(
					(c) => `<span class="indicator-pill ${c.color}" style="white-space: nowrap;">
						${esc(c.label)}${c.detail ? `<span style="font-weight: normal;">&nbsp;(${esc(c.detail)})</span>` : ""}
					</span>`
				)
				.join("")}
		</div>`;
	}

	reference_html(items, raw_tables) {
		const esc = frappe.utils.escape_html;
		let html = "";

		if (items.length) {
			html += this.table_html(
				ITEM_COLUMNS.map(([, label]) => label),
				items.map((item) =>
					ITEM_COLUMNS.map(([field, , type]) =>
						type === "number" && item[field] != null
							? format_number(item[field], null, field === "quantity" ? 0 : 2)
							: item[field]
					)
				),
				ITEM_COLUMNS.map(([, , type]) => type)
			);
		} else {
			html += `
				<div class="alert alert-warning">
					${__("No product table recognized. The tables found in the file are shown below as found.")}
				</div>`;
		}

		for (const table of raw_tables) {
			html += `<div class="h6" style="margin: 20px 0 8px;">${esc(table.source)}</div>`;
			html += this.table_html(table.headers, table.rows);
		}

		return html;
	}

	table_html(headers, rows, types = [], backgrounds = []) {
		const esc = frappe.utils.escape_html;
		// value: text, or {html} for a cell with its own markup
		const cell = (value, index) => {
			const align = types[index] === "number" ? ' class="text-right"' : "";
			const text =
				value && value.html
					? value.html
					: value == null || value === ""
					? '<span class="text-muted">—</span>'
					: esc(String(value));
			return `<td${align}>${text}</td>`;
		};
		const row_html = (row, index) => {
			const style = backgrounds[index] ? ` style="background: ${backgrounds[index]};"` : "";
			return `<tr${style}>${row.map(cell).join("")}</tr>`;
		};

		return `
			<div style="overflow-x: auto; margin-bottom: 16px;">
				<table class="table table-bordered table-condensed" style="margin: 0; font-size: 12px;">
					<thead>
						<tr>${headers.map((h) => `<th style="white-space: nowrap;">${esc(String(h ?? ""))}</th>`).join("")}</tr>
					</thead>
					<tbody>
						${rows.map(row_html).join("")}
					</tbody>
				</table>
			</div>`;
	}

	download() {
		if (!this.data || !this.data.items.length) {
			return;
		}

		const rows = [ITEM_COLUMNS.map(([, label]) => label)];

		for (const item of this.data.items) {
			rows.push(ITEM_COLUMNS.map(([field]) => item[field] ?? ""));
		}

		const name = (this.data.file_name || "pi").replace(/\.[^.]+$/, "");
		frappe.tools.downloadify(rows, null, `${name}_items`);
	}
}
