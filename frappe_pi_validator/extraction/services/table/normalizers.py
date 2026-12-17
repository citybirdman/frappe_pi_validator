from __future__ import annotations

import re
from typing import Any


def normalize_text(value: Any) -> str:
    if value is None:
        return ""

    return re.sub(r"\s+", " ", str(value)).strip()


def normalize_pr(value: str | None) -> str | None:
    """
    Ply rating as P + two digits:

        8PR, 8 P.R., PR8, 08 -> P08      4PR -> P04      14PR -> P14

    A valid ply rating is a multiple of 2 (P02, P04, P06 ... P16 ...).
    No PR in the document, or an odd / zero number (5PR, 9PR, 0PR)
    -> None.
    """

    if not value:
        return None

    text = normalize_text(value)

    # Already in output form: P04, P14
    output_form = re.fullmatch(r"P(\d{1,2})", text, re.IGNORECASE)

    if output_form:
        text = f"{output_form.group(1)}PR"

    match = re.search(
        r"""
        (?:
            (?P<number>\d+)\s*P\.?\s*R\.?
            |
            P\.?\s*R\.?\s*(?P<number_reverse>\d+)
        )
        """,
        text,
        re.IGNORECASE | re.VERBOSE,
    )

    if not match:
        return None

    number = int(match.group("number") or match.group("number_reverse"))

    # Multiple of 2: 2, 4, 6, 8, 10 ...
    if number < 2 or number % 2:
        return None

    return f"P{number:02d}"


def normalize_quantity(value: str | None) -> int | None:
    if not value:
        return None

    match = re.search(r"[\d,]+", value)

    if not match:
        return None

    try:
        return int(match.group(0).replace(",", ""))
    except ValueError:
        return None


def normalize_number(value: str | None) -> float | None:
    if value is None:
        return None

    text = normalize_text(value)

    if not text:
        return None

    text = text.replace(",", "")

    try:
        return float(text)
    except ValueError:
        return None


def normalize_currency(value: str | None) -> str | None:
    """Currency as ISO code: USD, US$, $ -> USD; EUR / GBP likewise."""

    if not value:
        return None

    text = normalize_text(value).upper()

    if text.startswith(("US$", "USD", "$")):
        return "USD"

    if text.startswith("€"):
        return "EUR"

    if text.startswith("£"):
        return "GBP"

    return text


def split_currency_amount(value: str) -> tuple[str | None, float | None]:
    text = normalize_text(value)

    match = re.match(
        r"^(US\$|USD|\$|EUR|€|GBP|£)?\s*([\d,]+(?:\.\d+)?)$",
        text,
        re.IGNORECASE,
    )

    if not match:
        return None, None

    currency = normalize_currency(match.group(1))
    amount = normalize_number(match.group(2))

    return currency, amount


def normalize_load_speed(value: str | None) -> str | None:
    """
    XL (reinforced) is not part of the load/speed rating:

        97W XL -> 97W
        112HXL -> 112H
        114/XL_V -> 114/XL_V   (Landsail notation, kept)
    """

    if not value:
        return None

    text = normalize_text(value)

    text = re.sub(
        r"\s*XL$",
        "",
        text,
        flags=re.IGNORECASE,
    )

    return text.upper()


def normalize_unit(value: str | None) -> str | None:
    if not value:
        return None

    text = normalize_text(value).upper().rstrip(".")

    mapping = {
        "PC": "PCS",
        "PCS": "PCS",
        "EA": "EA",
        "SET": "SET",
        "SETS": "SETS",
        "UNIT": "UNIT",
        "UNITS": "UNITS",
    }

    return mapping.get(text, text)


def format_size(value: str | None) -> str | None:
    """
    Size as shown in the results:

    1. Remove P, LT, C, Z, XL and any space:
           P225/70R15 -> 225/70R15    LT265/75R16 -> 265/75R16
           185R14C    -> 185R14       215/55ZR17  -> 215/55R17
           205/55 R16 -> 205/55R16

    2. Remove the dot of .00 / .50 / .25:
           7.50R16 -> 750R16    12.00R20 -> 1200R20    8.25R16 -> 825R16
       (315/80R22.5, 9.5R17.5, 18.4-38 keep their dot)

       Sizes with an X keep the dot:
           31X10.50R15 -> 31X10.50R15    27X8.50-14 -> 27X8.50-14
    """

    if not value:
        return value

    text = str(value).upper()

    for marker in ("XL", "LT", "P", "C", "Z"):
        text = text.replace(marker, "")

    text = re.sub(r"\s+", "", text)

    if "X" not in text:
        text = re.sub(r"\.(?=00|50|25)", "", text)

    return text or None
