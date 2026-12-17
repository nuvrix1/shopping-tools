"""Auditable recipe and user ingredient-demand contracts.

This module is deliberately independent from :mod:`price_compare.assistant`
and the shopping planner.  It gives future producers a small, typed boundary
for expressing a cooking need without deciding which marketplace offer will
fulfil it.  Quantities are kept as :class:`~decimal.Decimal` values so that a
later planner does not have to recover precision from floats.

``IngredientNeed`` contains one ``QuantityDimension``.  Aggregating needs may
therefore return more than one item for an ingredient: for example ``1 kg``
and ``500 ml`` remain two records instead of being silently treated as the
same quantity.  This is intentional evidence preservation.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Literal, Mapping


DimensionName = Literal["mass", "volume", "count"]
SourceName = Literal["recipe", "user", "mixed"]
DEMAND_CONTRACT_VERSION = "1"

MASS = "mass"
VOLUME = "volume"
COUNT = "count"
DIMENSIONS = frozenset({MASS, VOLUME, COUNT})


# Factors are expressed in grams and millilitres.  Decimal literals are used
# rather than floats so conversions are reproducible across Python versions.
_MASS_TO_G = {
    "g": Decimal("1"),
    "gram": Decimal("1"),
    "grams": Decimal("1"),
    "kg": Decimal("1000"),
    "oz": Decimal("28.349523125"),
    "ounce": Decimal("28.349523125"),
    "ounces": Decimal("28.349523125"),
    "lb": Decimal("453.59237"),
    "lbs": Decimal("453.59237"),
    "pound": Decimal("453.59237"),
    "pounds": Decimal("453.59237"),
}
_VOLUME_TO_ML = {
    "ml": Decimal("1"),
    "milliliter": Decimal("1"),
    "milliliters": Decimal("1"),
    "millilitre": Decimal("1"),
    "millilitres": Decimal("1"),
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

# Count units are intentionally grouped.  A package, bunch, and individual
# item are all count-like but are not interchangeable without package evidence.
_COUNT_UNITS = {
    "each": "each",
    "ea": "each",
    "ct": "each",
    "count": "each",
    "piece": "each",
    "pieces": "each",
    "pack": "pack",
    "package": "pack",
    "packages": "pack",
    "box": "pack",
    "bag": "pack",
    "bottle": "pack",
    "bottles": "pack",
    "can": "pack",
    "bunch": "bunch",
    "serving": "serving",
    "servings": "serving",
}

_UNIT_ALIASES = {
    "oz.": "oz",
    "lb.": "lb",
    "lbs.": "lb",
    "kg.": "kg",
    "g.": "g",
    "ea.": "each",
    "milliliter": "ml",
    "milliliters": "ml",
    "millilitre": "ml",
    "millilitres": "ml",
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


def _decimal(value: Any, *, field: str, positive: bool = False) -> Decimal:
    """Parse a finite Decimal without routing through binary float."""

    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a finite decimal")
    if isinstance(value, Decimal):
        result = value
    else:
        try:
            result = Decimal(str(value).replace(",", "").strip())
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(f"{field} must be a finite decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field} must be a finite decimal")
    if positive and result <= 0:
        raise ValueError(f"{field} must be greater than zero")
    return result


def _fraction(value: Any, *, field: str, default: Decimal) -> Decimal:
    if value is None or value == "":
        return default
    result = _decimal(value, field=field)
    if result < 0 or result > 1:
        raise ValueError(f"{field} must be between zero and one")
    return result


def _canonical_unit(unit: Any) -> str:
    if unit is None:
        raise ValueError("unit is required")
    value = str(unit).strip().casefold().replace("\u00a0", " ")
    value = _UNIT_ALIASES.get(value, value)
    if not value:
        raise ValueError("unit is required")
    return value


def _infer_dimension(unit: str) -> DimensionName | None:
    if unit in _MASS_TO_G:
        return MASS
    if unit in _VOLUME_TO_ML:
        return VOLUME
    if unit in _COUNT_UNITS:
        return COUNT
    return None


def _dimension(value: Any, unit: str) -> DimensionName:
    explicit = str(value).strip().casefold() if value is not None else ""
    aliases = {"weight": MASS, "mass": MASS, "vol": VOLUME, "volume": VOLUME,
               "count": COUNT, "piece": COUNT, "pieces": COUNT, "each": COUNT,
               }
    resolved = aliases.get(explicit)
    if resolved is not None:
        inferred = _infer_dimension(unit)
        if inferred is not None and inferred != resolved:
            raise ValueError(f"unit {unit!r} does not belong to {resolved} dimension")
        return resolved  # type: ignore[return-value]
    if explicit:
        raise ValueError(f"unsupported quantity dimension: {value!r}")
    inferred = _infer_dimension(unit)
    if inferred is None:
        raise ValueError(f"cannot infer quantity dimension from unit: {unit!r}")
    return inferred


def _decimal_output(value: Decimal | None) -> str | None:
    if value is None:
        return None
    # Fixed-point text is stable, JSON-safe, and does not lose Decimal data.
    return format(value, "f")


@dataclass(frozen=True, slots=True, init=False)
class QuantityDimension:
    """A positive quantity with an explicit physical dimension.

    The normal constructor is ``QuantityDimension(quantity, unit,
    dimension=None)``.  ``value`` and ``amount`` are accepted as keyword
    aliases for integrations that use those terms.  A dimension is inferred
    from known units when omitted.
    """

    quantity: Decimal
    unit: str
    dimension: DimensionName

    def __init__(
        self,
        quantity: Any = None,
        unit: Any = None,
        dimension: Any = None,
        *,
        value: Any = None,
        amount: Any = None,
    ) -> None:
        # Also tolerate the common ``(dimension, unit, quantity)`` positional
        # spelling.  Named arguments remain unambiguous.
        if isinstance(quantity, str) and quantity.strip().casefold() in DIMENSIONS:
            # Distinguish ``(dimension, unit, quantity)`` from
            # ``(dimension, quantity, unit)`` by whether the middle value is
            # numeric.  The latter form is occasionally emitted by tabular
            # recipe exporters.
            try:
                middle_is_number = not isinstance(unit, str) or _decimal(unit, field="quantity").is_finite()
            except ValueError:
                middle_is_number = False
            if middle_is_number and isinstance(dimension, (str, bytes)):
                quantity, unit, dimension = unit, dimension, quantity
            elif dimension is not None and not (isinstance(dimension, str) and dimension.strip().casefold() in DIMENSIONS):
                quantity, unit, dimension = dimension, unit, quantity
        elif isinstance(unit, str) and unit.strip().casefold() in DIMENSIONS:
            # ``(quantity, dimension, unit)``
            quantity, unit, dimension = quantity, dimension, unit
        if quantity is None:
            quantity = value if value is not None else amount
        elif value is not None or amount is not None:
            raise TypeError("quantity, value, and amount are aliases; provide one")
        parsed_unit = _canonical_unit(unit)
        parsed_dimension = _dimension(dimension, parsed_unit)
        parsed_quantity = _decimal(quantity, field="quantity", positive=True)
        object.__setattr__(self, "quantity", parsed_quantity)
        object.__setattr__(self, "unit", parsed_unit)
        object.__setattr__(self, "dimension", parsed_dimension)

    @property
    def value(self) -> Decimal:
        return self.quantity

    @property
    def amount(self) -> Decimal:
        return self.quantity

    def to_dict(self) -> dict[str, Any]:
        return {
            "quantity": _decimal_output(self.quantity),
            "unit": self.unit,
            "dimension": self.dimension,
        }

    as_dict = to_dict
    to_mapping = to_dict

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | "QuantityDimension") -> "QuantityDimension":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise TypeError("quantity dimension must be a mapping")
        quantity = value.get("quantity", value.get("value", value.get("amount")))
        return cls(
            quantity=quantity,
            unit=value.get("unit"),
            dimension=value.get("dimension", value.get("dim")),
        )

    from_dict = from_mapping


def _parse_confidence(value: Any) -> Decimal | str | None:
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.strip().casefold() in {"high", "medium", "low", "unknown", "unassessed"}:
        return value.strip().casefold()
    result = _decimal(value, field="confidence")
    if result < 0 or result > 1:
        raise ValueError("confidence must be between zero and one")
    return result


def _source(value: Any) -> SourceName:
    token = str(value or "").strip().casefold()
    aliases = {"recipe": "recipe", "user": "user", "mixed": "mixed"}
    result = aliases.get(token)
    if result is None:
        raise ValueError("source must be recipe or user")
    return result  # type: ignore[return-value]


@dataclass(frozen=True, slots=True, init=False)
class IngredientNeed:
    """One ingredient demand and the provenance needed to audit it."""

    ingredient: str
    quantity: QuantityDimension
    source: SourceName
    confidence: Decimal | str | None
    yield_factor: Decimal
    servings: Decimal | None
    edible_fraction: Decimal
    waste: Decimal

    def __init__(
        self,
        ingredient: Any = None,
        quantity: Any = None,
        source: Any = "recipe",
        confidence: Any = None,
        yield_factor: Any = None,
        servings: Any = None,
        edible_fraction: Any = None,
        waste: Any = None,
        *,
        name: Any = None,
        unit: Any = None,
        dimension: Any = None,
        amount: Any = None,
        value: Any = None,
        yield_: Any = None,
        yield_value: Any = None,
        waste_fraction: Any = None,
    ) -> None:
        if ingredient is None:
            ingredient = name
        elif name is not None and str(name).strip() != str(ingredient).strip():
            raise TypeError("ingredient and name refer to different values")
        ingredient_text = str(ingredient or "").strip()
        if not ingredient_text:
            raise ValueError("ingredient is required")
        if quantity is None:
            quantity = amount if amount is not None else value
        elif amount is not None or value is not None:
            raise TypeError("quantity, amount, and value are aliases; provide one")
        if isinstance(quantity, QuantityDimension):
            parsed_quantity = quantity
            if unit is not None or dimension is not None:
                supplied = QuantityDimension(parsed_quantity.quantity, unit or parsed_quantity.unit, dimension or parsed_quantity.dimension)
                if supplied != parsed_quantity:
                    raise ValueError("unit/dimension do not match quantity dimension")
        elif isinstance(quantity, Mapping):
            mapping = dict(quantity)
            if unit is not None:
                mapping.setdefault("unit", unit)
            if dimension is not None:
                mapping.setdefault("dimension", dimension)
            parsed_quantity = QuantityDimension.from_mapping(mapping)
        else:
            parsed_quantity = QuantityDimension(quantity, unit, dimension)
        if yield_ is not None or yield_value is not None:
            if yield_factor is not None:
                raise TypeError("yield_factor and yield_ are aliases; provide one")
            yield_factor = yield_ if yield_ is not None else yield_value
        parsed_yield = _decimal(Decimal("1") if yield_factor in (None, "") else yield_factor, field="yield_factor", positive=True)
        parsed_servings = None if servings in (None, "") else _decimal(servings, field="servings", positive=True)
        parsed_edible = _fraction(edible_fraction, field="edible_fraction", default=Decimal("1"))
        parsed_waste = waste_fraction if waste_fraction is not None else waste
        parsed_waste = _fraction(parsed_waste, field="waste", default=Decimal("0"))
        object.__setattr__(self, "ingredient", ingredient_text)
        object.__setattr__(self, "quantity", parsed_quantity)
        object.__setattr__(self, "source", _source(source))
        object.__setattr__(self, "confidence", _parse_confidence(confidence))
        object.__setattr__(self, "yield_factor", parsed_yield)
        object.__setattr__(self, "servings", parsed_servings)
        object.__setattr__(self, "edible_fraction", parsed_edible)
        object.__setattr__(self, "waste", parsed_waste)

    @property
    def name(self) -> str:
        return self.ingredient

    @property
    def amount(self) -> Decimal:
        return self.quantity.quantity

    @property
    def unit(self) -> str:
        return self.quantity.unit

    @property
    def dimension(self) -> DimensionName:
        return self.quantity.dimension

    @property
    def waste_fraction(self) -> Decimal:
        return self.waste

    @property
    def yield_(self) -> Decimal:
        return self.yield_factor

    def to_dict(self) -> dict[str, Any]:
        return {
            "ingredient": self.ingredient,
            "quantity": self.quantity.to_dict(),
            "source": self.source,
            "confidence": _decimal_output(self.confidence) if isinstance(self.confidence, Decimal) else self.confidence,
            "yield_factor": _decimal_output(self.yield_factor),
            "servings": _decimal_output(self.servings),
            "edible_fraction": _decimal_output(self.edible_fraction),
            "waste": _decimal_output(self.waste),
        }

    as_dict = to_dict
    to_mapping = to_dict

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | "IngredientNeed") -> "IngredientNeed":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise TypeError("ingredient need must be a mapping")
        raw_quantity = value.get("quantity", value.get("amount", value.get("value")))
        unit = value.get("unit")
        dimension = value.get("dimension", value.get("dim"))
        # Flattened producer mappings are accepted alongside the canonical
        # nested QuantityDimension shape.
        if isinstance(raw_quantity, Mapping):
            quantity = dict(raw_quantity)
            if unit is not None:
                quantity.setdefault("unit", unit)
            if dimension is not None:
                quantity.setdefault("dimension", dimension)
            unit = dimension = None
        else:
            quantity = raw_quantity
        return cls(
            ingredient=value.get("ingredient", value.get("name")),
            quantity=quantity,
            source=value.get("source", "recipe"),
            confidence=value.get("confidence"),
            yield_factor=value.get("yield_factor", value.get("yield")),
            servings=value.get("servings"),
            edible_fraction=value.get("edible_fraction"),
            waste=value.get("waste", value.get("waste_fraction")),
            unit=unit,
            dimension=dimension,
        )

    from_dict = from_mapping


def convert_dimension(quantity: QuantityDimension, to_unit: str) -> QuantityDimension | None:
    """Convert a quantity to ``to_unit`` when dimensions are compatible.

    ``None`` denotes a deliberately unconvertible pair, such as mass versus
    volume or an individual count versus a bunch.  No density assumptions are
    made here.
    """

    source = QuantityDimension.from_mapping(quantity.to_dict())
    target_unit = _canonical_unit(to_unit)
    if target_unit == source.unit:
        return source
    target_dimension = _infer_dimension(target_unit)
    if target_dimension is None or target_dimension != source.dimension:
        return None
    if source.dimension == MASS:
        converted = source.quantity * _MASS_TO_G[source.unit] / _MASS_TO_G[target_unit]
    elif source.dimension == VOLUME:
        converted = source.quantity * _VOLUME_TO_ML[source.unit] / _VOLUME_TO_ML[target_unit]
    else:
        if _COUNT_UNITS.get(source.unit) != _COUNT_UNITS.get(target_unit):
            return None
        converted = source.quantity
    return QuantityDimension(converted, target_unit, source.dimension)


def convert_quantity(value: Any, from_unit: str, to_unit: str | None = None, *, dimension: str | None = None) -> Any:
    """Compatibility conversion helper.

    For ``convert_quantity(QuantityDimension(...), "kg")`` a new
    ``QuantityDimension`` is returned.  For numeric input, use the familiar
    ``convert_quantity(value, from_unit, to_unit)`` form and receive a
    ``Decimal`` (or ``None`` when incompatible).
    """

    if isinstance(value, QuantityDimension):
        target = from_unit if to_unit is None else to_unit
        return convert_dimension(value, target)
    if to_unit is None:
        raise TypeError("to_unit is required for numeric quantity conversion")
    source = QuantityDimension(value, from_unit, dimension)
    converted = convert_dimension(source, to_unit)
    return None if converted is None else converted.quantity


def convert_need(need: IngredientNeed, to_unit: str) -> IngredientNeed | None:
    """Convert one need while retaining all provenance metadata."""

    parsed = IngredientNeed.from_mapping(need.to_dict())
    converted = convert_dimension(parsed.quantity, to_unit)
    if converted is None:
        return None
    return IngredientNeed(
        ingredient=parsed.ingredient,
        quantity=converted,
        source=parsed.source,
        confidence=parsed.confidence,
        yield_factor=parsed.yield_factor,
        servings=parsed.servings,
        edible_fraction=parsed.edible_fraction,
        waste=parsed.waste,
    )


def _merge_source(left: SourceName, right: SourceName) -> SourceName:
    if left == right:
        return left
    return "mixed"


def _merge_metadata(rows: list[IngredientNeed]) -> dict[str, Any]:
    # Metadata is evidence, not a quantity.  Preserve a common value; when
    # records disagree, use conservative/unknown values instead of inventing
    # a blended recipe parameter.
    source: SourceName = rows[0].source
    for row in rows[1:]:
        source = _merge_source(source, row.source)
    confidences = [row.confidence for row in rows]
    numeric = [item for item in confidences if isinstance(item, Decimal)]
    confidence: Decimal | str | None
    if numeric and len(numeric) == len(confidences):
        confidence = min(numeric)
    elif all(item == confidences[0] for item in confidences):
        confidence = confidences[0]
    else:
        confidence = None
    def common(name: str) -> Any:
        values = [getattr(row, name) for row in rows]
        return values[0] if all(item == values[0] for item in values) else None
    return {
        "source": source,
        "confidence": confidence,
        "yield_factor": common("yield_factor") or Decimal("1"),
        "servings": common("servings"),
        "edible_fraction": common("edible_fraction") if common("edible_fraction") is not None else Decimal("1"),
        "waste": common("waste") if common("waste") is not None else Decimal("0"),
    }


def aggregate_needs(needs: Iterable[IngredientNeed | Mapping[str, Any]]) -> list[IngredientNeed]:
    """Sum compatible needs while retaining mixed dimensions as separate rows.

    Inputs are emitted in first-seen ingredient/dimension order.  Mass and
    volume units can be mixed within their own dimension; count units only
    combine when their package family is identical.
    """

    rows = [IngredientNeed.from_mapping(item) for item in needs]
    # Each bucket stores source rows and the running quantity in the first
    # row's unit.  Keeping the first unit makes the output readable and stable.
    buckets: list[dict[str, Any]] = []
    for row in rows:
        key = row.ingredient.casefold()
        chosen: dict[str, Any] | None = None
        for bucket in buckets:
            if bucket["key"] != key:
                continue
            candidate = convert_dimension(row.quantity, bucket["unit"])
            if candidate is not None:
                chosen = bucket
                bucket["quantity"] += candidate.quantity
                bucket["rows"].append(row)
                break
        if chosen is None:
            buckets.append({
                "key": key,
                "ingredient": row.ingredient,
                "unit": row.unit,
                "dimension": row.dimension,
                "quantity": row.amount,
                "rows": [row],
            })
    result: list[IngredientNeed] = []
    for bucket in buckets:
        metadata = _merge_metadata(bucket["rows"])
        quantity = QuantityDimension(bucket["quantity"], bucket["unit"], bucket["dimension"])
        result.append(IngredientNeed(bucket["ingredient"], quantity, **metadata))
    return result


# Names that read naturally to callers and make the boundary discoverable.
aggregate_demands = aggregate_needs
aggregate = aggregate_needs
convert = convert_dimension


__all__ = [
    "COUNT",
    "DIMENSIONS",
    "MASS",
    "VOLUME",
    "DimensionName",
    "DEMAND_CONTRACT_VERSION",
    "IngredientNeed",
    "QuantityDimension",
    "aggregate",
    "aggregate_demands",
    "aggregate_needs",
    "convert",
    "convert_dimension",
    "convert_need",
    "convert_quantity",
]
