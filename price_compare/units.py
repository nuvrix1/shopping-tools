"""Unit normalization used by the comparison report.

The parser deliberately keeps the source unit and package text.  These helpers
only provide a comparable base unit when the dimensionality is unambiguous.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
from typing import Optional


UNAVAILABLE_RE = re.compile(
    r"out\s*of\s*stock|sold\s*out|unavailable",
    re.IGNORECASE,
)


MASS_TO_G = {
    "oz": Decimal("28.349523125"),
    "ounce": Decimal("28.349523125"),
    "ounces": Decimal("28.349523125"),
    "lb": Decimal("453.59237"),
    "lbs": Decimal("453.59237"),
    "pound": Decimal("453.59237"),
    "pounds": Decimal("453.59237"),
    "g": Decimal("1"),
    "gram": Decimal("1"),
    "grams": Decimal("1"),
    "kg": Decimal("1000"),
}
MASS_TO_OZ = {
    unit: grams / MASS_TO_G["oz"]
    for unit, grams in MASS_TO_G.items()
}

# Volume is kept as a separate dimension from mass.  The constants use exact
# decimal approximations suitable for shopping arithmetic; callers must not
# infer a mass/volume conversion without an ingredient density.
VOLUME_TO_ML = {
    "ml": Decimal("1"),
    "milliliter": Decimal("1"),
    "milliliters": Decimal("1"),
    "fl oz": Decimal("29.5735295625"),
    "fluid ounce": Decimal("29.5735295625"),
    "fluid ounces": Decimal("29.5735295625"),
    "l": Decimal("1000"),
    "liter": Decimal("1000"),
    "liters": Decimal("1000"),
    "litre": Decimal("1000"),
    "litres": Decimal("1000"),
    "cup": Decimal("236.5882365"),
    "cups": Decimal("236.5882365"),
    "tbsp": Decimal("14.78676478125"),
    "tablespoon": Decimal("14.78676478125"),
    "tablespoons": Decimal("14.78676478125"),
    "tsp": Decimal("4.92892159375"),
    "teaspoon": Decimal("4.92892159375"),
    "teaspoons": Decimal("4.92892159375"),
    "pt": Decimal("473.176473"),
    "pint": Decimal("473.176473"),
    "pints": Decimal("473.176473"),
    "qt": Decimal("946.352946"),
    "quart": Decimal("946.352946"),
    "quarts": Decimal("946.352946"),
    "gal": Decimal("3785.411784"),
    "gallon": Decimal("3785.411784"),
    "gallons": Decimal("3785.411784"),
}

COUNT_UNITS = {
    "ct": "each",
    "count": "each",
    "each": "each",
    "ea": "each",
    "piece": "each",
    "pieces": "each",
    "bag": "pack",
    "bags": "pack",
    "box": "pack",
    "boxes": "pack",
    "bottle": "pack",
    "bottles": "pack",
    "can": "pack",
    "cans": "pack",
    "carton": "pack",
    "cartons": "pack",
    "case": "pack",
    "cases": "pack",
    "jar": "pack",
    "jars": "pack",
    "container": "pack",
    "containers": "pack",
    "bunch": "bunch",
    "pack": "pack",
    "packs": "pack",
    "package": "pack",
    "packages": "pack",
    "serving": "serving",
    "servings": "serving",
}


def canonical_unit(unit: str | None) -> str | None:
    """Return a stable unit token while retaining unknown units."""

    if unit is None:
        return None
    value = unit.strip().casefold()
    value = value.replace("\u00a0", " ")
    aliases = {
        "oz.": "oz",
        "lb.": "lb",
        "lbs.": "lb",
        "pound(s)": "lb",
        "ounce(s)": "oz",
        "kg.": "kg",
        "g.": "g",
        "ea.": "each",
        "bch": "bunch",
        "per bag": "pack",
        "milliliter": "ml",
        "milliliters": "ml",
        "millilitre": "ml",
        "millilitres": "ml",
        "fl oz": "fl oz",
        "fl. oz.": "fl oz",
        "floz": "fl oz",
        "fluid ounce": "fl oz",
        "fluid ounces": "fl oz",
        "liter": "l",
        "liters": "l",
        "litre": "l",
        "litres": "l",
        "tablespoon": "tbsp",
        "tablespoons": "tbsp",
        "teaspoon": "tsp",
        "teaspoons": "tsp",
        "pint": "pt",
        "pints": "pt",
        "quart": "qt",
        "quarts": "qt",
        "gallon": "gal",
        "gallons": "gal",
    }
    return aliases.get(value, value)


def parse_decimal(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        result = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"not a decimal: {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"not a finite decimal: {value!r}")
    return result


def convert_quantity(value: object, from_unit: str, to_unit: str) -> Optional[Decimal]:
    """Convert a mass quantity or a compatible count quantity.

    ``None`` means the units are not dimensionally comparable (for example a
    bunch and a pound).  Count units are intentionally not converted to packs;
    package identity belongs in the matching layer.
    """

    source = canonical_unit(from_unit)
    target = canonical_unit(to_unit)
    if source is None or target is None:
        return None
    if source in MASS_TO_G and target in MASS_TO_G:
        return parse_decimal(value) * MASS_TO_G[source] / MASS_TO_G[target]
    if source in VOLUME_TO_ML and target in VOLUME_TO_ML:
        return parse_decimal(value) * VOLUME_TO_ML[source] / VOLUME_TO_ML[target]
    if source in COUNT_UNITS and target in COUNT_UNITS:
        source_dim = COUNT_UNITS[source]
        target_dim = COUNT_UNITS[target]
        if source_dim == target_dim:
            return parse_decimal(value)
    return None


def unit_price_to_base(price: object, unit: str) -> tuple[Decimal, str] | None:
    """Convert a displayed unit price to dollars per ``lb`` or per ``each``."""

    normalized = canonical_unit(unit)
    amount = parse_decimal(price)
    if normalized in MASS_TO_G:
        # Price per source unit -> price per pound.
        return amount * (MASS_TO_G["lb"] / MASS_TO_G[normalized]), "lb"
    if normalized in VOLUME_TO_ML:
        # Normalize volume prices to dollars per litre, mirroring mass prices
        # being normalized to dollars per pound.
        return amount * (VOLUME_TO_ML["l"] / VOLUME_TO_ML[normalized]), "l"
    if normalized in COUNT_UNITS:
        return amount, COUNT_UNITS[normalized]
    return None


def cents_to_dollars(cents: int) -> str:
    return f"{Decimal(cents) / Decimal(100):.2f}"
