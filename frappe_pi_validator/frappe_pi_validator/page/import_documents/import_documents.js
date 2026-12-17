// Copyright (c) 2026, Ahmed Zaytoon and contributors
// For license information, please see license.txt

// Import Documents: upload a shipment's documents (commercial invoice,
// packing list, certificate of origin, bill of lading, item reference
// mapping, in any grouping), read them with Claude, check them, and
// make the draft Purchase Invoice and Packing List
// (frappe_pi_validator.import_documents).

frappe.pages["import-documents"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Import Documents"),
		single_column: true,
	});

	new ImportDocuments(page);
};

const ID_METHOD = "frappe_pi_validator.import_documents.";

const ID_DOCUMENT_COLUMNS = [
	["commercial_invoice", __("Commercial Invoice")],
	["packing_list", __("Packing List")],
	["certificate_of_origin", __("Certificate of Origin")],
	["bill_of_lading", __("Bill of Lading")],
];

const ID_CELL_COLORS = {
	green: "var(--green-50, #eaf7ef)",
	red: "var(--red-50, #fdecec)",
	yellow: "var(--yellow-50, #fff7e0)",
};

const ID_STATUS = {
	green: ["green", __("Match")],
	red: ["red", __("Mismatch")],
	yellow: ["yellow", __("Missing")],
};

const ID_MATCHED_BY = {
	manual: __("Chosen manually"),
	mapping: __("Mapping file"),
	invoice: __("Same as invoice line"),
	size_pattern: __("Size + pattern"),
};

class ImportDocuments {
	constructor(page) {
		this.page = page;
		this.reset();

		this.page.add_button(__("Add Files"), () => this.upload(), { icon: "upload" });
		this.read_button = this.page.add_button(__("Read Documents"), () => this.read(), {
			btn_class: "btn-primary",
		});
		this.page.add_menu_item(__("Clear"), () => {
			this.reset();
			this.render();
		});

		this.company_field = this.page.add_field({
			fieldtype: "Link",
			fieldname: "company",
			label: __("Company"),
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			change: () => this.evaluate(),
		});

		this.supplier_field = this.page.add_field({
			fieldtype: "Link",
			fieldname: "supplier",
			label: __("Supplier"),
			options: "Supplier",
			change: () => this.set_edit("supplier", this.supplier_field.get_value()),
		});

		this.year_field = this.page.add_field({
			fieldtype: "Link",
			fieldname: "production_year",
			label: __("Production Year"),
			options: "Production Year",
			description: __("For lines without a production year"),
			change: () => this.set_edit("production_year", this.year_field.get_value()),
		});

		this.title_field = this.page.add_field({
			fieldtype: "Data",
			fieldname: "title",
			label: __("Shipment Title"),
			change: () => this.set_edit("title", this.title_field.get_value()),
		});

		this.$body = $(`<div class="import-documents"></div>`).appendTo(this.page.main);
		this.render();
	}

	reset() {
		this.uploads = [];
		this.files = null;
		this.data = null;
		this.edits = { ci: {}, pl: {} };
		this.purchase_invoice = null;
		this.packing_list = null;

		for (const field of ["supplier_field", "year_field", "title_field"]) {
			if (this[field]) {
				this[field].set_value("");
			}
		}
	}

	// Upload and reading

	upload() {
		new frappe.ui.FileUploader({
			allow_multiple: true,
			make_attachments_public: false,
			restrictions: {
				allowed_file_types: [".pdf", ".xlsx", ".xlsm", ".xls", ".png", ".jpg", ".jpeg", ".gif", ".webp"],
			},
			on_success: (file_doc) => {
				if (!this.uploads.some((u) => u.file_url === file_doc.file_url)) {
					this.uploads.push({ file_url: file_doc.file_url, file_name: file_doc.file_name });
				}
				// New files: what was read before no longer applies.
				this.files = null;
				this.data = null;
				this.render();
			},
		});
	}

	remove_upload(index) {
		this.uploads.splice(index, 1);
		this.files = null;
		this.data = null;
		this.render();
	}

	read() {
		if (!this.uploads.length) {
			frappe.msgprint(__("Add the shipment's files first."));
			return;
		}

		frappe.dom.freeze(__("Claude is reading the documents <br> This might take a few minutes..."));

		frappe
			.call({
				method: ID_METHOD + "read_documents",
				args: { file_urls: this.uploads.map((u) => u.file_url) },
			})
			.then((r) => this.wait_for(r.message.job_id, Date.now()))
			.catch(() => frappe.dom.unfreeze());
	}

	wait_for(job_id, started) {
		const MAX_WAIT = 21 * 60 * 1000;

		setTimeout(() => {
			frappe
				.call({ method: ID_METHOD + "read_result", args: { job_id } })
				.then((r) => {
					const result = r.message || {};

					if (result.status === "running" && Date.now() - started < MAX_WAIT) {
						this.wait_for(job_id, started);
						return;
					}

					frappe.dom.unfreeze();

					if (result.status !== "done") {
						frappe.msgprint({
							title: __("Documents not read"),
							message:
								result.message ||
								__("Reading took too long. Check that the background workers are running."),
							indicator: "red",
						});
						return;
					}

					this.files = result.files;
					this.edits = { ci: {}, pl: {} };
					this.purchase_invoice = null;
					this.packing_list = null;
					this.evaluate();
				})
				.catch(() => frappe.dom.unfreeze());
		}, 3000);
	}

	set_edit(key, value) {
		value = value || null;

		if ((this.edits[key] || null) === value) {
			return;
		}

		this.edits[key] = value;
		this.evaluate();
	}

	set_row_edit(table, index, key, value) {
		const row = (this.edits[table][index] = this.edits[table][index] || {});

		if ((row[key] || null) === (value || null)) {
			return;
		}

		row[key] = value || null;
		this.evaluate();
	}

	evaluate() {
		if (!this.files) {
			this.render();
			return;
		}

		return frappe
			.call({
				method: ID_METHOD + "evaluate",
				args: {
					files: this.files,
					edits: this.edits,
					company: this.company_field.get_value(),
				},
				freeze: true,
				freeze_message: __("Checking..."),
			})
			.then((r) => {
				this.data = r.message;
				this.render();
			});
	}

	// Creation

	args() {
		return { files: this.files, edits: this.edits, company: this.company_field.get_value() };
	}

	create_purchase_invoice() {
		frappe.confirm(__("Create the draft Purchase Invoice?"), () =>
			frappe
				.call({
					method: ID_METHOD + "create_purchase_invoice",
					args: this.args(),
					freeze: true,
					freeze_message: __("Creating Purchase Invoice..."),
				})
				.then((r) => {
					this.purchase_invoice = r.message;
					frappe.show_alert({
						message: __("Purchase Invoice {0} created (Draft)", [r.message]),
						indicator: "green",
					});
					this.render();
				})
		);
	}

	create_packing_list() {
		if (!this.purchase_invoice) {
			frappe.msgprint(__("Create the Purchase Invoice first."));
			return;
		}

		frappe
			.call({
				method: ID_METHOD + "create_packing_list",
				args: { ...this.args(), purchase_invoice: this.purchase_invoice },
				freeze: true,
				freeze_message: __("Creating Packing List..."),
			})
			.then((r) => {
				this.packing_list = r.message;
				frappe.show_alert({
					message: __("Packing List {0} created (Draft)", [r.message]),
					indicator: "green",
				});
				this.render();
			});
	}

	// Rendering

	render() {
		if (!this.$body) {
			return;
		}

		let html = this.documents_html();

		if (this.data) {
			html += this.warnings_html();
			html += this.validation_html();
			html += this.ci_html();
			html += this.pl_html();
			html += this.pi_html();
			html += this.create_html();
		}

		this.$body.html(html);
		this.bind();
	}

	bind() {
		this.$body.find(".id-remove").on("click", (e) => this.remove_upload($(e.currentTarget).data("index")));
		this.$body.find(".id-create-pi").on("click", () => this.create_purchase_invoice());
		this.$body.find(".id-create-pl").on("click", () => this.create_packing_list());

		if (!this.data) {
			return;
		}

		this.$body.find(".id-ci-item").each((_, cell) => {
			const index = $(cell).data("row");
			this.make_control(cell, "Link", "Item", this.data.ci_items[index].item_code, (value) =>
				this.set_row_edit("ci", index, "item_code", value)
			);
		});

		this.$body.find(".id-pl-item").each((_, cell) => {
			const index = $(cell).data("row");
			this.make_control(cell, "Link", "Item", this.data.pl_items[index].item_code, (value) =>
				this.set_row_edit("pl", index, "item_code", value)
			);
		});

		this.$body.find(".id-pl-year").each((_, cell) => {
			const index = $(cell).data("row");
			const row = this.data.pl_items[index];
			this.make_control(
				cell,
				"Link",
				"Production Year",
				row.year_from_default ? "" : row.production_year,
				(value) => this.set_row_edit("pl", index, "production_year", value)
			);
		});

		this.$body.find(".id-pl-container").each((_, cell) => {
			const index = $(cell).data("row");
			this.make_control(cell, "Data", null, this.data.pl_items[index].container_no, (value) =>
				this.set_row_edit("pl", index, "cntr_no", (value || "").toUpperCase())
			);
		});
	}

	make_control(cell, fieldtype, options, value, on_change) {
		let ready = false;

		const control = frappe.ui.form.make_control({
			parent: $(cell),
			df: {
				fieldtype,
				options,
				fieldname: "value",
				get_query:
					options === "Item" ? () => ({ filters: { disabled: 0, has_variants: 0 } }) : undefined,
				change: () => ready && on_change(control.get_value()),
			},
			render_input: true,
			only_input: true,
		});

		control.set_value(value || "").then(() => (ready = true));
	}

	card(title, content, right = "") {
		return `
			<div class="frappe-card" style="padding: 16px; margin-bottom: 16px;">
				<div style="display: flex; flex-wrap: wrap; gap: 8px; justify-content: space-between; align-items: center; margin-bottom: 12px;">
					<div class="h6" style="margin: 0;">${title}</div>
					<div class="text-muted small">${right}</div>
				</div>
				${content}
			</div>`;
	}

	pill(color, text) {
		return `<span class="indicator-pill ${color}" style="white-space: nowrap;">${frappe.utils.escape_html(text)}</span>`;
	}

	documents_html() {
		const esc = frappe.utils.escape_html;

		if (!this.uploads.length) {
			return this.card(
				__("1. Documents"),
				`<div class="text-muted text-center" style="padding: 40px 0;">
					${__(
						"Add the shipment's files (PDF, Excel or images): commercial invoice, packing list, certificate of origin, bill of lading and the optional item reference mapping. One file may hold several documents."
					)}
				</div>`
			);
		}

		const read = {};

		for (const file of (this.data && this.data.files) || []) {
			read[file.file_url] = file;
		}

		const rows = this.uploads.map((upload, index) => {
			const file = read[upload.file_url];
			let found = `<span class="text-muted">${__("Not read yet")}</span>`;
			let status = this.pill("gray", __("Uploaded"));

			if (file && file.error) {
				found = `<span class="text-danger">${esc(file.error)}</span>`;
				status = this.pill("red", __("Not read"));
			} else if (file) {
				found = file.documents.length
					? file.documents
							.map((d) =>
								this.pill(
									d.type === "other" ? "gray" : "blue",
									d.label + (d.pages ? ` · ${d.pages}` : "")
								)
							)
							.join(" ")
					: `<span class="text-muted">${__("No document recognized")}</span>`;
				status = this.pill("green", __("Read"));
			}

			return [
				{ html: `<a href="${esc(upload.file_url)}" target="_blank">${esc(upload.file_name)}</a>` },
				{ html: `<div style="display: flex; flex-wrap: wrap; gap: 4px;">${found}</div>` },
				{ html: status },
				{
					html: `<button class="btn btn-xs btn-default id-remove" data-index="${index}" title="${__(
						"Remove"
					)}">×</button>`,
				},
			];
		});

		let html = this.table_html([__("File"), __("Documents found"), __("Status"), ""], rows);

		if (this.data) {
			const h = this.data.header;
			const stat = (label, value) => `
				<div class="col-sm-3" style="margin-bottom: 12px;">
					<div class="text-muted small">${label}</div>
					<div style="font-weight: 600; margin-top: 2px;">${
						value ? esc(String(value)) : `<span class="text-muted">—</span>`
					}</div>
				</div>`;

			html += `<div class="row" style="margin-top: 8px;">
				${stat(__("Supplier"), h.supplier || (h.supplier_detected ? __("{0} (no Supplier matched)", [h.supplier_detected]) : ""))}
				${stat(__("Supplier Invoice No"), h.bill_no)}
				${stat(__("Invoice Date · Currency"), [h.invoice_date, h.currency].filter(Boolean).join(" · "))}
				${stat(__("B/L No · Vessel"), [h.bl_no, h.vessel].filter(Boolean).join(" · "))}
			</div>
			${
				h.has_mapping
					? `<div class="text-muted small">${__("Item Reference Mapping: {0} references matched to Items", [h.reference_count])}</div>`
					: `<div class="text-muted small">${__("No Item Reference Mapping: items are matched by size and pattern.")}</div>`
			}`;
		}

		return this.card(__("1. Documents"), html);
	}

	warnings_html() {
		const warnings = this.data.warnings || [];

		if (!warnings.length) {
			return "";
		}

		return `<div class="alert alert-warning" style="margin-bottom: 16px;">
			${warnings.map((w) => frappe.utils.escape_html(w)).join("<br>")}
		</div>`;
	}

	validation_html() {
		const esc = frappe.utils.escape_html;

		const cell = (c) => {
			if (!c) {
				return { html: `<span class="text-muted">—</span>` };
			}
			if (c.status === null && c.value === null) {
				return { html: `<span class="text-muted">${__("Not uploaded")}</span>` };
			}
			return {
				html: c.value ? esc(c.value) : `<span class="text-muted">${__("Not found")}</span>`,
				background: ID_CELL_COLORS[c.status],
			};
		};

		const rows = this.data.validation.map((row) => [
			{ html: `<b>${esc(row.label)}</b>` },
			row.erpnext && row.erpnext.status === "yellow"
				? { html: `<span class="text-muted">${__("Not set")}</span>`, background: ID_CELL_COLORS.yellow }
				: cell(row.erpnext),
			...ID_DOCUMENT_COLUMNS.map(([type]) => cell(row.documents[type])),
			{ html: this.pill(...ID_STATUS[row.status]) },
		]);

		const legend = `
			${this.pill("green", __("Matches"))} ${this.pill("red", __("Does not match"))} ${this.pill(
			"yellow",
			__("Missing / not verifiable")
		)}`;

		return this.card(
			__("2. Validation"),
			this.table_html(
				[__("Field"), __("ERPNext"), ...ID_DOCUMENT_COLUMNS.map(([, label]) => label), __("Status")],
				rows
			) +
				`<div class="text-muted small">${__(
					"ERPNext values come from the Supplier and the Company (Tax ID)."
				)}</div>`,
			legend
		);
	}

	item_cell(row, index, cls) {
		const by = row.matched_by ? ID_MATCHED_BY[row.matched_by] : __("No item found");
		return {
			html: `<div style="min-width: 180px;"><div class="${cls}" data-row="${index}"></div>
				<div class="small ${row.item_code ? "text-muted" : "text-danger"}">${by}</div></div>`,
			background: row.item_code ? null : ID_CELL_COLORS.red,
		};
	}

	ci_html() {
		const rows = this.data.ci_items.map((row, index) => [
			index + 1,
			row.ref,
			row.brand || row.brand_as_written,
			row.size,
			row.pr,
			row.pattern,
			row.load_speed_rating,
			row.description,
			this.number(row.quantity, 0),
			this.number(row.unit_price, 2),
			this.number(row.amount, 2),
			this.item_cell(row, index, "id-ci-item"),
		]);

		const total = this.data.ci_total;
		const charges = this.data.charges.map((c) => `${c.description} ${this.number(c.amount, 2)}`).join(" · ");

		return this.card(
			__("3. Commercial Invoice Items"),
			rows.length
				? this.table_html(
						[
							"#",
							__("Supplier Ref"),
							__("Brand"),
							__("Size"),
							__("PR"),
							__("Pattern"),
							__("Load / Speed"),
							__("Description"),
							__("Qty"),
							__("Unit Price"),
							__("Amount"),
							__("Item"),
						],
						rows,
						[8, 9, 10]
				  )
				: `<div class="text-muted">${__("No Commercial Invoice found in the files.")}</div>`,
			__("{0} items · {1} pcs · {2}", [
				rows.length,
				this.number(total.quantity, 0),
				this.number(total.amount, 2) + " " + (this.data.header.currency || ""),
			]) + (charges ? ` · ${charges}` : "")
		);
	}

	pl_html() {
		const rows = this.data.pl_items.map((row, index) => [
			{ html: `<div class="id-pl-container" data-row="${index}" style="min-width: 130px;"></div>` },
			row.seal_no,
			row.brand || row.brand_as_written,
			row.size,
			row.pattern,
			{
				html: `<div class="id-pl-year" data-row="${index}" style="min-width: 90px;"></div>${
					row.year_from_default
						? `<div class="small text-muted">${__("Default: {0}", [row.production_year])}</div>`
						: ""
				}`,
				background: row.production_year ? null : ID_CELL_COLORS.yellow,
			},
			this.number(row.quantity, 0),
			row.gross_weight ? this.number(row.gross_weight, 0) : "",
			this.item_cell(row, index, "id-pl-item"),
			row.problems.length
				? { html: `<span class="text-danger small">${row.problems.map(frappe.utils.escape_html).join("<br>")}</span>` }
				: { html: `<span class="text-success small">${__("OK")}</span>` },
		]);

		const total = this.data.pl_total;

		return this.card(
			__("4. Packing List Items"),
			this.table_html(
				[
					__("Container No"),
					__("Seal No"),
					__("Brand"),
					__("Size"),
					__("Pattern"),
					__("Production Year"),
					__("Qty"),
					__("G.W. (kg)"),
					__("Item"),
					__("Check"),
				],
				rows,
				[6, 7]
			) +
				(this.data.pl_from_documents
					? ""
					: `<div class="text-muted small">${__(
							"No Packing List was uploaded: rows come from the Commercial Invoice. Enter the container numbers."
					  )}</div>`),
			(this.data.pl_from_documents ? __("From the uploaded Packing List") : __("From the Commercial Invoice")) +
				" · " +
				__("{0} pcs", [this.number(total.quantity, 0)])
		);
	}

	pi_html() {
		const esc = frappe.utils.escape_html;

		const rows = this.data.pi_lines.map((line) => [
			{ html: `<a href="/app/item/${encodeURIComponent(line.item_code)}">${esc(line.item_code)}</a><div class="small text-muted">${esc(line.item_name || "")}</div>` },
			line.production_year
				? line.production_year
				: { html: `<span class="text-danger">${__("Missing")}</span>`, background: ID_CELL_COLORS.yellow },
			{ html: `<a href="/app/purchase-order/${encodeURIComponent(line.purchase_order)}">${esc(line.purchase_order)}</a>` },
			[line.order_confirmation_no, line.order_confirmation_date].filter(Boolean).join(" · "),
			this.number(line.open_qty, 0),
			this.number(line.qty, 0),
			this.number(line.po_rate, 2),
			line.rate !== line.po_rate
				? { html: this.number(line.rate, 2), background: ID_CELL_COLORS.yellow }
				: this.number(line.rate, 2),
			line.rate !== line.po_rate ? __("Differs from PO rate; invoice rate used") : "",
		]);

		let html = rows.length
			? this.table_html(
					[
						__("Item"),
						__("Year"),
						__("Purchase Order"),
						__("Order Conf. No / Date"),
						__("Open Qty"),
						__("To Invoice"),
						__("PO Rate"),
						__("Invoice Rate"),
						__("Note"),
					],
					rows,
					[4, 5, 6, 7]
			  )
			: `<div class="text-muted">${
					this.data.header.supplier
						? __("No open Purchase Order quantity found for these items.")
						: __("Choose the Supplier to find its open Purchase Orders.")
			  }</div>`;

		if (this.data.charges.length) {
			html += this.table_html(
				[__("Taxes and Charges"), __("Type"), __("Consider For"), __("Amount")],
				this.data.charges.map((c) => [c.description, __("Actual"), __("Valuation and Total"), this.number(c.amount, 2)]),
				[3]
			);
		}

		return this.card(
			__("5. Purchase Invoice Lines (FIFO over open Purchase Orders)"),
			html,
			__("{0} pcs · oldest order confirmation first", [this.number(this.data.pi_total.quantity, 0)])
		);
	}

	create_html() {
		const esc = frappe.utils.escape_html;
		const h = this.data.header;
		const link = (doctype, name) =>
			`<a href="/app/${frappe.router.slug(doctype)}/${encodeURIComponent(name)}" target="_blank">${esc(name)}</a>`;

		const pi = `
			<div class="col-sm-6">
				<div style="border: 1px solid var(--border-color); border-radius: 8px; padding: 14px; height: 100%;">
					<div style="font-weight: 600; margin-bottom: 6px;">${__("Purchase Invoice (Draft)")}</div>
					<div class="text-muted small" style="margin-bottom: 10px;">
						${__("Supplier Invoice No")}: <b>${esc(h.bill_no || "—")}</b> ·
						${__("Title")}: ${esc(h.title || "—")} ·
						${__("Supplier")}: ${esc(h.supplier || "—")}
					</div>
					${
						this.purchase_invoice
							? `<div class="text-success">${__("Created")} ${link("Purchase Invoice", this.purchase_invoice)}</div>`
							: `<button class="btn btn-primary btn-sm id-create-pi">${__("Create Purchase Invoice")}</button>`
					}
				</div>
			</div>`;

		const pl = `
			<div class="col-sm-6">
				<div style="border: 1px solid var(--border-color); border-radius: 8px; padding: 14px; height: 100%;">
					<div style="font-weight: 600; margin-bottom: 6px;">${__("Packing List (Draft)")}</div>
					<div class="text-muted small" style="margin-bottom: 10px;">
						${__("Rows per container, item and production year, up to the invoiced quantities.")}
					</div>
					${
						this.packing_list
							? `<div class="text-success">${__("Created")} ${link("Packing List", this.packing_list)}</div>`
							: `<button class="btn btn-default btn-sm id-create-pl" ${
									this.purchase_invoice ? "" : "disabled"
							  }>${__("Create Packing List")}</button>`
					}
				</div>
			</div>`;

		return this.card(__("6. Create Drafts"), `<div class="row">${pi}${pl}</div>`);
	}

	number(value, precision) {
		return value == null || value === "" ? "" : format_number(value, null, precision);
	}

	// cells: plain values, or {html, background}; numeric: column indexes
	table_html(headers, rows, numeric = []) {
		const esc = frappe.utils.escape_html;

		const cell = (value, index) => {
			const object = value && typeof value === "object";
			const content = object
				? value.html
				: value == null || value === ""
				? '<span class="text-muted">—</span>'
				: esc(String(value));
			const style = [];

			if (numeric.includes(index)) {
				style.push("text-align: right");
			}

			if (object && value.background) {
				style.push(`background: ${value.background}`);
			}

			return `<td${style.length ? ` style="${style.join("; ")}"` : ""}>${content}</td>`;
		};

		return `
			<div style="overflow-x: auto; margin-bottom: 12px;">
				<table class="table table-bordered table-condensed" style="margin: 0; font-size: 12px;">
					<thead>
						<tr>${headers.map((h) => `<th style="white-space: nowrap;">${esc(String(h ?? ""))}</th>`).join("")}</tr>
					</thead>
					<tbody>
						${rows.map((row) => `<tr>${row.map(cell).join("")}</tr>`).join("")}
					</tbody>
				</table>
			</div>`;
	}
}
