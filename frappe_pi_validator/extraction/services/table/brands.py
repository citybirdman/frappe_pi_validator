"""
Tire brands: only the brands of the Brand list are output.

The list is set by the caller (set_known_brands), in Frappe the site's
Brand records; there is no built-in list. A brand written in a PI that
is not in the list is left empty.

Records with a suffix match on their base name too:

    GOODRIDE-TH, GOODRIDE-TBR (TH)  <- GOODRIDE
    LINGLONG-CN, LINGLONG-TH        <- LINGLONG
    LEAO-TH                         <- LEAO

A base name of one record gives that record (LEAO -> LEAO-TH); of
several, the base name itself (GOODRIDE), which item matching compares
with each of them. A full record name in the PI gives that record.

Matching is whole-word and case-insensitive (Goodride, GOOD-RIDE).
"""

from __future__ import annotations

import re

# Words used in tread / product names; never a brand.
NOT_BRANDS = {
    "ALL", "SEASON", "SEASONS", "SPORT", "SPORTS", "CITY", "PLUS", "ECO",
    "TOURING", "WINTER", "SUMMER", "ENDURO", "CLASSIC", "TRAILER",
    "DRIVE", "STEER", "CARGO", "VAN", "RADIAL", "TRUCK", "HIGHWAY",
    "TERRAIN", "MUD", "ROAD", "EXTRA", "LOAD", "TUBELESS", "DESERT",
    "HAWK", "COMFORT", "PREMIUM", "ULTRA", "SUPER", "SPEED", "GRIP",
    "POWER", "MAX", "PRO", "TOUR", "LIGHT", "HEAVY", "DUTY", "SNOW",
    "RAIN", "WET", "DRY", "TRAIL", "RIB", "LUG", "TRACTION", "UHP",
    "OTHER", "OTHERS",
}

# Brand list in use (set_known_brands), and the names matched in the
# text: record names and base names -> brand output.
_active_brands: list[str] = []
_aliases: dict[str, str] = {}
_regex_cache: dict[tuple, re.Pattern] = {}


def base_name(name: str) -> str:
    """GOODRIDE-TBR (TH) -> GOODRIDE, LINGLONG-CN -> LINGLONG, BLACK ARROW -> BLACK ARROW."""

    text = re.sub(r"\s*\([^)]*\)", "", str(name))

    return " ".join(text.split("-")[0].split())


def set_known_brands(names) -> None:
    """The brand list (as written, e.g. the Brand records of a Frappe site)."""

    global _active_brands, _aliases

    _active_brands = [
        " ".join(str(name).split())
        for name in (names or [])
        if str(name or "").strip() and not is_not_brand(" ".join(str(name).split()))
    ]

    records_by_base: dict[str, list[str]] = {}

    for name in _active_brands:
        records_by_base.setdefault(_key(base_name(name)), []).append(name)

    _aliases = {}

    for records in records_by_base.values():
        base = base_name(records[0])
        _aliases[_key(base)] = records[0] if len(records) == 1 else base.upper()

    # A full record name gives that record.
    for name in _active_brands:
        _aliases[_key(name)] = name


def known_brands() -> list[str]:
    return list(_active_brands)


def _key(name: str) -> str:
    """Double Star, DOUBLESTAR, Double-Star -> DOUBLESTAR."""

    return re.sub(r"[^A-Z0-9]", "", str(name).upper())


def _name_regex(name: str) -> str:
    """Letters of the name, spaces / hyphens between them optional."""

    letters = [re.escape(ch) for ch in re.sub(r"[\s\-]", "", name)]

    return r"[\s\-]?".join(letters)


def _brand_regex() -> re.Pattern:
    key = tuple(_active_brands)

    if key not in _regex_cache:
        # Longest names first: GOODRIDE-TH wins over GOODRIDE.
        names = sorted(
            set(_active_brands) | {base_name(name) for name in _active_brands},
            key=len,
            reverse=True,
        )
        _regex_cache.clear()
        _regex_cache[key] = re.compile(
            r"(?<![A-Z0-9-])("
            + "|".join(_name_regex(name) for name in names)
            + r")(?![A-Z0-9-])",
            re.IGNORECASE,
        )

    return _regex_cache[key]


def find_known_brand(text: str) -> tuple[str, int, int] | None:
    """(brand as written in the brand list, start, end) of the first known brand."""

    if not _active_brands:
        return None

    match = _brand_regex().search(text or "")

    if not match:
        return None

    found = _key(match.group(1))
    canonical = _aliases.get(found, " ".join(match.group(1).upper().split()))

    return canonical, match.start(1), match.end(1)


def canonical_brand(value):
    """
    The brand of a value as output: the Brand list form of the brand
    it names (Goodride -> GOODRIDE, Leao -> LEAO-TH), or None when it
    names no brand of the list (HANKOOK not in the list, ORDER, FLAP).
    """

    if value in (None, ""):
        return None

    found = find_known_brand(" ".join(str(value).split()))

    return found[0] if found else None


def is_not_brand(word: str) -> bool:
    return str(word).upper() in NOT_BRANDS


def fill_truncated_brands(rows: list[dict]) -> None:
    """
    Fixed-width description columns cut the brand off:

        ... M+S Esr MAX        ... ESr MAXX        ... ESr M

    When one known brand runs through the table, a row whose product
    text ends in the start of it (or has only that cut-off start as
    brand) gets the full brand. Tables with several brands are left
    as they are. rows: cell dicts; "_tail" = last product-text word.
    """

    found = {
        canonical_brand(row.get("brand"))
        for row in rows
        if row.get("brand") and find_known_brand(str(row["brand"]))
    }

    if len(found) != 1:
        return

    brand = found.pop()
    key = _key(brand)

    for row in rows:

        current = row.get("brand")

        if current and _key(current) == key:
            continue

        # Cut-off start taken as brand: MAXX -> MAXXIS
        if current and not find_known_brand(str(current)):
            if key.startswith(_key(current)):
                row["brand"] = brand
            continue

        tail = _key(row.get("_tail") or "")

        if not current and tail and (
            key.startswith(tail)
            # glued to the word before: IEsrMAX -> MAX
            or any(key.startswith(tail[i:]) for i in range(len(tail) - 2) if len(tail) - i >= 3)
        ):
            row["brand"] = brand
