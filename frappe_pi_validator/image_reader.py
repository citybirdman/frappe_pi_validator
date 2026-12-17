"""
PI images read by Claude, then processed by the engine:

    - image files (PNG / JPG / GIF / WEBP)
    - scanned PDF pages (no text)
    - pictures in a PDF page or an .xlsx sheet, when the engine finds
      no items in the text / cells

Small pictures and banners (logos, stamps, header strips) are ignored
(see is_large).

Claude only transcribes the pictures into rows and cells, as written.
The rows are saved as a temporary .xlsx and run through the engine's
Excel path, so table detection, size / pattern parsing, item matching
and the supplier / buyer / date reading work as for any spreadsheet.

Pure Python (no frappe import). The API key and model come from the
caller (KSA Customization Settings); without a key the SDK uses
ANTHROPIC_API_KEY or an `ant auth login` profile.
"""

from __future__ import annotations

import base64
import io
import json
import os
import tempfile
from typing import Any

import anthropic
import pdfplumber
from openpyxl import Workbook, load_workbook
from PIL import Image

DEFAULT_MODEL = "claude-sonnet-5-5"

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

# Claude rejects images over 8000 px or ~5 MB; larger pictures are
# scaled down (text stays readable at this size).
MAX_SIDE = 4000
MAX_BYTES = 4_500_000

# Pictures worth reading; smaller ones are logos, stamps, banners.
MIN_SIDE = 200  # px, short side
MIN_AREA = 150_000  # px
MAX_ASPECT = 5  # long side / short side (banners are wider)
MIN_PAGE_WIDTH = 0.4  # PDF: share of the page
MIN_PAGE_HEIGHT = 0.2

# PDF pages rendered for Claude; at most MAX_IMAGES per request.
RENDER_DPI = 200
MAX_IMAGES = 20

PROMPT = """These images are one tire proforma invoice, sales contract or commercial invoice (its pages or pictures, in order).

Transcribe them into rows and cells, top to bottom, exactly as written - a faithful copy, not a summary:

- Every line of text above and below the table is one row (one cell per text block on that line), including the seller's name, the buyer (TO / MESSRS ...), addresses, invoice number and date.
- The items table: the header row(s) as written, then one row per item with one cell per column, in the table's column order. Keep empty cells as "" so columns stay aligned. When the table continues on the next image, continue its rows without repeating the header.
- Copy text as written (sizes like 205/55R16, patterns, load/speed like 91V, codes). Do not translate, correct or complete anything.
- Numbers: digits only with a decimal point - no thousand separators, no currency symbols (12,236.60 US$ -> 12236.60).
- Leave out logos and stamps without text. If a cell is unreadable, write "?".
"""

SCHEMA = {
	"type": "object",
	"properties": {
		"rows": {
			"type": "array",
			"items": {"type": "array", "items": {"type": "string"}},
		}
	},
	"required": ["rows"],
	"additionalProperties": False,
}


NO_KEY = "The Claude API key is missing or invalid. Set the Anthropic API Key in KSA Customization Settings."


class ImageReadError(Exception):
	"""The image could not be read (shown to the user)."""


def is_image(file_name: str) -> bool:
	return os.path.splitext(file_name)[1].lower() in IMAGE_EXTENSIONS


def is_large(width: float, height: float) -> bool:
	"""A picture that can hold a table, not a logo, stamp or banner."""

	short, long = sorted((width, height))

	return short >= MIN_SIDE and width * height >= MIN_AREA and long <= MAX_ASPECT * short


def open_image(file_path: str) -> Image.Image:
	"""First frame (GIF) as RGB."""

	image = Image.open(file_path)
	image.seek(0)

	return image.convert("RGB")


# PDF


def pdf_pages(file_path: str, text_threshold: int) -> list[dict]:
	"""
	Per page: {"index", "scanned": less text than text_threshold,
	"pictures": has a large picture (not a logo or banner)}.
	"""

	pages = []

	with pdfplumber.open(file_path) as pdf:
		for index, page in enumerate(pdf.pages):
			text = (page.extract_text() or "").strip()
			width, height = float(page.width), float(page.height)

			pictures = any(
				picture["width"] >= MIN_PAGE_WIDTH * width
				and picture["height"] >= MIN_PAGE_HEIGHT * height
				and picture["width"] <= MAX_ASPECT * picture["height"]
				for picture in page.images
			)

			pages.append({"index": index, "scanned": len(text) < text_threshold, "pictures": pictures})

	return pages


def has_content(image: Image.Image) -> bool:
	"""
	The printed area (non-white pixels) is large: a scanned page that is
	blank, or holds only a logo, stamp or banner, is skipped.
	"""

	ink = image.convert("L").point(lambda value: 255 if value < 200 else 0)
	box = ink.getbbox()

	return bool(box) and is_large(box[2] - box[0], box[3] - box[1])


def render_pdf_pages(file_path: str, indexes: list[int]) -> list[Image.Image]:
	with pdfplumber.open(file_path) as pdf:
		return [pdf.pages[index].to_image(resolution=RENDER_DPI).original.convert("RGB") for index in indexes]


def pdf_subset(file_path: str, indexes: list[int]) -> str:
	"""Temporary PDF with only these pages (the caller deletes it)."""

	import pypdfium2

	source = pypdfium2.PdfDocument(file_path)
	subset = pypdfium2.PdfDocument.new()
	subset.import_pages(source, pages=indexes)

	with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as temp_file:
		path = temp_file.name

	subset.save(path)
	subset.close()
	source.close()

	return path


# Excel


def xlsx_pictures(file_path: str) -> list[Image.Image]:
	"""Large pictures pasted in the sheets of an .xlsx / .xlsm, sheet by sheet."""

	workbook = load_workbook(file_path)
	pictures = []

	for sheet in workbook.worksheets:
		for picture in getattr(sheet, "_images", []):
			try:
				image = Image.open(io.BytesIO(picture._data()))
				image.seek(0)
				image = image.convert("RGB")
			except Exception:
				continue

			if is_large(*image.size):
				pictures.append(image)

	return pictures


# Claude


def _image_block(image: Image.Image) -> dict[str, Any]:
	"""PNG (or JPEG when large), within Claude's limits."""

	if max(image.size) > MAX_SIDE:
		image = image.copy()
		image.thumbnail((MAX_SIDE, MAX_SIDE))

	buffer = io.BytesIO()
	image.save(buffer, format="PNG", optimize=True)
	media_type = "image/png"

	if buffer.tell() > MAX_BYTES:
		buffer = io.BytesIO()
		image.save(buffer, format="JPEG", quality=90)
		media_type = "image/jpeg"

	return {
		"type": "image",
		"source": {
			"type": "base64",
			"media_type": media_type,
			"data": base64.standard_b64encode(buffer.getvalue()).decode("utf-8"),
		},
	}


def request_json(
	content: list[dict[str, Any]],
	schema: dict[str, Any],
	api_key: str | None = None,
	model: str | None = None,
	subject: str = "image",
) -> dict[str, Any]:
	"""
	One Claude request (content blocks, prompt last) answered as JSON
	matching the schema. Errors are raised as ImageReadError with a
	user-facing message; subject names what is read ("image", "file").
	"""

	client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()

	try:
		with client.beta.messages.stream(
			model=model or DEFAULT_MODEL,
			max_tokens=64000,
			thinking={"type": "adaptive"},
			output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
			# A declined request is re-run on Anthropic's recommended model.
			betas=["server-side-fallback-2026-07-01"],
			fallbacks="default",
			messages=[{"role": "user", "content": content}],
		) as stream:
			response = stream.get_final_message()
	except anthropic.AuthenticationError:
		raise ImageReadError(NO_KEY)
	except TypeError as error:
		# No key anywhere: the SDK can't build the request.
		if "authentication" in str(error).lower():
			raise ImageReadError(NO_KEY)
		raise
	except anthropic.RateLimitError:
		raise ImageReadError("Claude is busy (rate limit). Try again in a minute.")
	except anthropic.BadRequestError as error:
		raise ImageReadError(f"Claude could not read this {subject}: {error.message}")
	except anthropic.APIStatusError as error:
		raise ImageReadError(f"Claude API error ({error.status_code}). Try again later.")
	except anthropic.APIConnectionError:
		raise ImageReadError("Could not reach the Claude API. Check the server's internet connection.")

	if response.stop_reason == "refusal":
		raise ImageReadError(f"Claude declined to read this {subject}.")

	if response.stop_reason == "max_tokens":
		raise ImageReadError(f"The {subject} has too much text to read in one go.")

	text = next((block.text for block in response.content if block.type == "text"), "")

	try:
		return json.loads(text)
	except ValueError:
		raise ImageReadError("Claude's answer could not be read. Try again.")


def transcribe_images(
	images: list[Image.Image], api_key: str | None = None, model: str | None = None
) -> list[list[str]]:
	"""Rows and cells of the images (in order), as written."""

	if not images:
		return []

	if len(images) > MAX_IMAGES:
		raise ImageReadError(f"Too many pages or pictures to read ({len(images)}; at most {MAX_IMAGES}).")

	content = [_image_block(image) for image in images] + [{"type": "text", "text": PROMPT}]
	answer = request_json(content, SCHEMA, api_key=api_key, model=model)

	try:
		rows = answer["rows"]
	except (KeyError, TypeError):
		raise ImageReadError("Claude's answer could not be read. Try again.")

	return [[str(cell) for cell in row] for row in rows if any(str(cell).strip() for cell in row)]


def transcribe(file_path: str, api_key: str | None = None, model: str | None = None) -> list[list[str]]:
	"""Rows and cells of an image file, as written."""

	return transcribe_images([open_image(file_path)], api_key=api_key, model=model)


def _cell(value: str) -> Any:
	"""Numbers as numbers, so the engine reads quantities and prices."""

	text = value.strip()

	try:
		number = float(text)
	except ValueError:
		return text or None

	return int(number) if number.is_integer() and "." not in text else number


def rows_to_xlsx(rows: list[list[str]], title: str = "Image") -> str:
	"""Temporary .xlsx with the rows (the caller deletes it)."""

	workbook = Workbook()
	sheet = workbook.active
	sheet.title = title[:31]

	for row in rows:
		sheet.append([_cell(value) for value in row])

	with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as temp_file:
		path = temp_file.name

	workbook.save(path)

	return path
