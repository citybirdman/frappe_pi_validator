"""
Bridge between the extraction engine and Frappe.

Pure Python (no frappe import), so it can be tested outside a bench:

    from frappe_pi_validator.pi_extractor import extract_document
    data = extract_document("/path/PI.pdf", "PI.pdf")
"""

from __future__ import annotations

from typing import Any

# Item fields returned to the PI Validator page, in display order.
ITEM_FIELDS = [
    "item_no",
    "brand",
    "size",
    "pattern",
    "load_index",
    "speed_rating",
    "pr",
    "sidewall",
    "description",
    "quantity",
    "unit",
    "unit_price",
    "amount",
    "currency",
    "qty_in_40hq",
]

NUMERIC_FIELDS = {"quantity", "unit_price", "amount", "qty_in_40hq"}


def _value(field: str, value: Any) -> Any:
    if value in (None, ""):
        return None

    if field in NUMERIC_FIELDS:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    return str(value)


def _tables(result) -> list[tuple[str, Any]]:
    """(source, table) for every PDF page and Excel sheet table."""

    tables = [
        (f"Page {page.page_number}", table)
        for page in result.pages
        for table in page.tables
    ]

    tables += [
        (f"Sheet {sheet.name}", table)
        for sheet in result.sheets
        for table in sheet.tables
    ]

    return tables


def _has_items(result) -> bool:
    return any(
        table.extraction_method != "raw" and table.rows
        for _source, table in _tables(result)
    )


def _read_pictures(images, label: str, file_name: str, claude: dict | None):
    """Engine result of pictures read by Claude (as a sheet named label)."""

    import os

    from frappe_pi_validator.extraction.services.document_service import (
        DocumentService,
    )
    from frappe_pi_validator import image_reader

    rows = image_reader.transcribe_images(images, **(claude or {}))
    xlsx_path = image_reader.rows_to_xlsx(rows, label)

    try:
        result = DocumentService().process(xlsx_path, file_name)
    finally:
        os.remove(xlsx_path)

    model = (claude or {}).get("model") or image_reader.DEFAULT_MODEL
    result.metadata["engine"] = f"claude ({model}) + {result.metadata.get('engine') or 'excel'}"

    return result


def _add_pictures(result, pictures, warning: str):
    """The pictures' rows as extra sheets of result."""

    result.sheets += pictures.sheets
    result.warnings.append(warning)
    result.metadata["engine"] = f"{result.metadata.get('engine')} + {pictures.metadata['engine']}"

    return result


def _process_pdf(file_path: str, file_name: str, claude: dict | None):
    """
    Pages with text go through the engine as usual. Scanned pages (no
    text) are read by Claude instead of OCR; so are pages with a large
    picture when the text has no items (a pictured table).
    """

    import os

    from frappe_pi_validator.extraction.processors.pdf import OCR_TEXT_THRESHOLD
    from frappe_pi_validator.extraction.services.document_service import (
        DocumentService,
    )
    from frappe_pi_validator import image_reader

    pages = image_reader.pdf_pages(file_path, OCR_TEXT_THRESHOLD)
    text_pages = [page["index"] for page in pages if not page["scanned"]]
    # A scanned page without a large picture is blank (or a logo only).
    claude_pages = [page["index"] for page in pages if page["scanned"] and page["pictures"]]

    result = None

    if text_pages:
        if len(text_pages) == len(pages):
            result = DocumentService().process(file_path, file_name)
        else:
            subset_path = image_reader.pdf_subset(file_path, text_pages)

            try:
                result = DocumentService().process(subset_path, file_name)
            finally:
                os.remove(subset_path)

            # Page numbers of the original file
            for page, index in zip(result.pages, text_pages):
                page.page_number = index + 1

        if not _has_items(result):
            claude_pages += [page["index"] for page in pages if not page["scanned"] and page["pictures"]]

    claude_pages = sorted(claude_pages)
    images = image_reader.render_pdf_pages(file_path, claude_pages)

    # Skip pages whose printed area is only a logo, stamp or banner.
    kept = [(index, image) for index, image in zip(claude_pages, images) if image_reader.has_content(image)]

    if not kept:
        if result is None:
            raise image_reader.ImageReadError("This PDF has no text and no pictures to read.")

        return result

    numbers = ", ".join(str(index + 1) for index, _image in kept)
    pictures = _read_pictures(
        [image for _index, image in kept],
        f"Pages {numbers}" if len(kept) > 1 else f"Page {numbers}",
        file_name,
        claude,
    )
    warning = f"Read by Claude from page(s) {numbers} (scanned or pictured)."

    if result is None:
        pictures.document_type = "pdf (scanned)"
        pictures.warnings.append(warning)
        return pictures

    return _add_pictures(result, pictures, warning)


def _process_xlsx(file_path: str, file_name: str, claude: dict | None):
    """Cells through the engine; pictures read by Claude when the cells have no items."""

    from frappe_pi_validator.extraction.services.document_service import (
        DocumentService,
    )
    from frappe_pi_validator import image_reader

    result = DocumentService().process(file_path, file_name)

    if _has_items(result):
        return result

    images = image_reader.xlsx_pictures(file_path)

    if not images:
        return result

    pictures = _read_pictures(images, "Pictures", file_name, claude)

    return _add_pictures(result, pictures, f"Read by Claude from {len(images)} picture(s) in the sheet.")


def _process(file_path: str, file_name: str, claude: dict | None):
    """
    Engine result of the file. Claude reads what the engine cannot:
    image files, scanned PDF pages, and pictured tables in PDFs and
    .xlsx files (small pictures and banners are ignored). Its rows are
    then processed by the engine as a spreadsheet.

    claude: {"api_key": ..., "model": ...} (optional)
    """

    import os

    from frappe_pi_validator.extraction.services.document_service import (
        DocumentService,
    )
    from frappe_pi_validator import image_reader

    extension = os.path.splitext(file_name)[1].lower()

    if image_reader.is_image(file_name):
        result = _read_pictures([image_reader.open_image(file_path)], "Image", file_name, claude)
        result.document_type = "image"
        return result

    if extension == ".pdf":
        return _process_pdf(file_path, file_name, claude)

    if extension in (".xlsx", ".xlsm"):
        return _process_xlsx(file_path, file_name, claude)

    return DocumentService().process(file_path, file_name)


def extract_document(file_path: str, file_name: str, claude: dict | None = None) -> dict[str, Any]:
    """
    Run the engine on a file and return:

        items:       product rows (canonical fields) for the child table
        raw_tables:  tables found without recognizable product columns
        summary:     counts and totals
        result:      full engine output (JSON-serializable)
    """

    result = _process(file_path, file_name, claude)

    items: list[dict[str, Any]] = []
    raw_tables: list[dict[str, Any]] = []

    for source, table in _tables(result):

        if table.extraction_method == "raw":
            raw_tables.append(
                {
                    "source": source,
                    "headers": table.headers,
                    "rows": table.rows,
                }
            )
            continue

        for row in table.rows:

            cells = dict(zip(table.headers, row))

            item = {
                field: _value(field, cells.get(field))
                for field in ITEM_FIELDS
            }
            item["source"] = source
            item["extraction_method"] = table.extraction_method

            # Joined rating kept for pages that still show one column.
            item["load_speed_rating"] = (
                f"{item['load_index'] or ''}{item['speed_rating'] or ''}" or None
            )

            items.append(item)

    currencies = sorted({item["currency"] for item in items if item["currency"]})

    summary = {
        "document_type": result.document_type,
        "item_count": len(items),
        "total_quantity": sum(item["quantity"] or 0 for item in items),
        "total_amount": round(sum(item["amount"] or 0 for item in items), 2),
        "currency": ", ".join(currencies),
        "raw_table_count": len(raw_tables),
        "engine": result.metadata.get("engine"),
        "warnings": list(result.warnings),
    }

    return {
        "items": items,
        "raw_tables": raw_tables,
        "summary": summary,
        "result": result.model_dump(mode="json"),
    }
