// Copyright (c) 2026, Ahmed Zaytoon and contributors
// For license information, please see license.txt

// Ready Goods: like the PI Validator, but compares quantities only, with
// the supplier's pending Purchase Order quantities
// (ready_goods.compare_quantities).

frappe.pages["ready-goods"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Ready Goods"),
		single_column: true,
	});

	new ReadyGoods(page);
};

const RG_ITEM_COLUMNS = [
	["buyer", __("Buyer")],
	["order_no", __("Order No")],
	["item_code", __("Matched Item Code")],
	["item_no", __("Item No / Code")],
	["brand", __("Brand")],
	["size", __("Size")],
	["pattern", __("Pattern")],
	["load_index", __("Load Index")],
	["speed_rating", __("Speed Rating")],
	["pr", __("PR")],
	["description", __("Description")],
	["quantity", __("Open Qty"), "number"],
	["quantity_column", __("Qty Taken From")],
];

// [field, label, type, precision]
const RG_COMPARISON_COLUMNS = [
	["item_code", __("Item Code")],
	["tire_size", __("Tire Size")],
	["file_qty", __("Qty (File)"), "number", 0],
	["ref_qty", __("Qty (Pending PO)"), "number", 0],
	["categories", __("Matching")],
];

const RG_STATUS_COLORS = {
	green: "var(--green-100, #d8f5e1)",
	orange: "var(--orange-100, #fde8d0)",
	red: "var(--red-100, #fbd9d9)",
};

class ReadyGoods {
	constructor(page) {
		this.page = page;
		this.data = null;
		this.comparison = [];
		this.supplier = null;

		this.page.add_button(__("Upload File"), () => this.upload(), { icon: "upload" });
		this.page.add_button(__("Refresh"), () => this.refresh(), { icon: "refresh" });
		this.page.add_menu_item(__("Download CSV"), () => this.download());

		// Supplier whose pending Purchase Order quantities are compared.
		this.supplier_field = this.page.add_field({
			fieldtype: "Link",
			fieldname: "supplier",
			label: __("Supplier"),
			options: "Supplier",
			change: () => {
				const value = this.supplier_field.get_value() || null;

				if (value !== this.supplier) {
					this.supplier = value;
					this.evaluate();
				}
			},
		});

		this.$body = $(`<div class="ready-goods"></div>`).appendTo(this.page.main);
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
		// Claude reads the file in a background job (it can take
		// minutes); poll for the result.
		frappe.dom.freeze(__("Claude is reading the file <br> This might take a few minutes..."));

		frappe
			.call({
				method: "frappe_pi_validator.api.extract_ready_goods",
				args: { file_url },
			})
			.then((r) => this.wait_for(r.message.job_id, Date.now()))
			.catch(() => frappe.dom.unfreeze());
	}

	wait_for(job_id, started) {
		const MAX_WAIT = 16 * 60 * 1000;

		setTimeout(() => {
			frappe
				.call({
					method: "frappe_pi_validator.api.ready_goods_result",
					args: { job_id },
				})
				.then((r) => {
					const result = r.message || {};

					if (result.status === "running" && Date.now() - started < MAX_WAIT) {
						this.wait_for(job_id, started);
						return;
					}

					frappe.dom.unfreeze();

					if (result.status !== "done") {
						frappe.msgprint({
							title: __("File not read"),
							message:
								result.message ||
								__("Reading the file took too long. Check that the background workers are running."),
							indicator: "red",
						});
						return;
					}

					this.loaded(result.data);
				})
				.catch(() => frappe.dom.unfreeze());
		}, 3000);
	}

	loaded(data) {
		this.data = data;
		this.comparison = [];

		// Supplier recognized in the file, when none is chosen yet
		// (setting it runs the comparison through its change event).
		const detected = (this.data.invoice || {}).supplier;

		if (!this.supplier && detected && detected.supplier) {
			this.supplier_field.set_value(detected.supplier);
		} else {
			this.evaluate();
		}
	}

	refresh() {
		if (!this.data) {
			frappe.msgprint(__("Upload a file first."));
			return;
		}

		this.supplier = this.supplier_field.get_value() || null;
		this.evaluate();
	}

	evaluate() {
		if (!this.data) {
			return;
		}

		return frappe
			.call({
				method: "frappe_pi_validator.api.evaluate_ready_goods",
				args: {
					items: this.data.items,
					supplier: this.supplier,
				},
				freeze: true,
				freeze_message: __("Matching items..."),
			})
			.then((r) => {
				this.data.items = r.message.items;
				this.comparison = r.message.comparison;
				this.render();
			});
	}

	render_empty() {
		this.$body.html(`
			<div class="text-muted text-center" style="padding: 60px 0;">
				${__("Upload a ready goods file (PDF, XLSX, XLSM, XLS or an image) to extract its quantities.")}
			</div>
		`);
	}

	render() {
		const { summary, items, raw_tables, file_name } = this.data;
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
					${stat(__("Document Type"), summary.document_type)}
					${stat(
						__("Supplier (in file)"),
						((this.data.invoice || {}).supplier || {}).name || __("Not found")
					)}
				</div>
				${
					summary.quantity_basis
						? `<div class="text-muted small" style="margin-bottom: 6px;">${__("Quantity")}: ${esc(summary.quantity_basis)}</div>`
						: ""
				}
				${
					summary.warnings && summary.warnings.length
						? `<div class="text-warning small">${summary.warnings.map(esc).join("<br>")}</div>`
						: ""
				}
			</div>`;

		html += this.section_html(
			this.supplier
				? __("Matching with pending orders of {0}", [esc(this.supplier)])
				: __("Matching Items"),
			this.comparison_html()
		);

		html += this.section_html(__("Read by Claude (Reference)"), this.reference_html(items, raw_tables));

		this.$body.html(html);
		this.make_item_code_controls();

		this.$body.find(".rg-category").on("click", (e) => {
			const key = $(e.currentTarget).data("key") || null;
			this.category_filter = this.category_filter === key ? null : key;
			this.render();
		});
	}

	make_item_code_controls() {
		// Item code of a matching row can be changed (or set when none
		// was found); it applies to all the file rows behind it.
		this.$body.find(".rg-item-code").each((_, cell) => {
			const row = this.comparison[$(cell).data("row")];

			const control = frappe.ui.form.make_control({
				parent: $(cell).find(".rg-item-code-input"),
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

		if (!this.supplier) {
			html += `<div class="text-muted small" style="margin-bottom: 8px;">
				${__("Choose a Supplier to compare quantities with its pending Purchase Orders.")}
			</div>`;
		}

		html += this.categories_html();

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
				html: `<div class="rg-item-code" data-row="${index}" style="min-width: 200px;">
					<div class="rg-item-code-input"></div>${manual}
				</div>`,
			};
		};

		html += this.table_html(
			RG_COMPARISON_COLUMNS.map(([, label]) => label),
			rows.map(({ row, index }) =>
				RG_COMPARISON_COLUMNS.map(([field, , type, precision]) =>
					field === "item_code"
						? item_code_cell(row, index)
						: field === "categories"
						? { html: this.badges_html(row.categories) }
						: type === "number" && row[field] != null
						? format_number(row[field], null, precision)
						: row[field]
				)
			),
			RG_COMPARISON_COLUMNS.map(([, , type]) => type),
			rows.map(({ row }) => RG_STATUS_COLORS[row.status])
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
			return `<span class="indicator-pill ${color} rg-category" data-key="${key || ""}"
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
				RG_ITEM_COLUMNS.map(([, label]) => label),
				items.map((item) =>
					RG_ITEM_COLUMNS.map(([field, , type]) =>
						type === "number" && item[field] != null ? format_number(item[field], null, 0) : item[field]
					)
				),
				RG_ITEM_COLUMNS.map(([, , type]) => type)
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
		if (!this.comparison.length) {
			return;
		}

		const rows = [RG_COMPARISON_COLUMNS.map(([, label]) => label)];

		for (const row of this.comparison) {
			rows.push(
				RG_COMPARISON_COLUMNS.map(([field]) =>
					field === "categories" ? row.categories.map((c) => c.label).join(", ") : row[field] ?? ""
				)
			);
		}

		const name = (this.data.file_name || "ready_goods").replace(/\.[^.]+$/, "");
		frappe.tools.downloadify(rows, null, `${name}_quantities`);
	}
}
