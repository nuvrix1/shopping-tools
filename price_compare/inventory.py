"""Small, auditable inventory contracts for a kitchen purchasing loop.

The module intentionally has no GUI, planner, or marketplace concerns.  It
keeps physical stock separate from purchase offers and exposes three narrow
operations that a future kitchen workflow can compose:

* :class:`InventoryLot` records one received lot and its provenance;
* :class:`InventoryLedger` consumes usable stock in FEFO order; and
* reorder policies turn the remaining available quantity into deterministic
  suggestions.

Decimal values are serialized as strings so a save/load round trip does not
silently introduce binary-float error.  File writes use the repository's
stdlib-only locking and atomic replacement helpers.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
import json
from pathlib import Path
import threading
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .atomic_io import atomic_write_text, exclusive_file_lock
from .units import (
    COUNT_UNITS,
    MASS_TO_G,
    VOLUME_TO_ML,
    canonical_unit as shared_canonical_unit,
    convert_quantity,
)


INVENTORY_SCHEMA_VERSION = "1"


class InsufficientInventoryError(ValueError):
    """Raised when a demand cannot be fulfilled from usable inventory."""

    def __init__(self, item_id: str, requested: Decimal, available: Decimal, unit: str) -> None:
        self.item_id = item_id
        self.requested = requested
        self.available = available
        self.unit = unit
        super().__init__(
            f"insufficient inventory for {item_id}: requested {requested} {unit}, "
            f"available {available} {unit}"
        )


def _coalesced_alias(
    value: Mapping[str, Any],
    fields: Sequence[str],
    *,
    field_name: str,
    default: Any = None,
    normalize: Callable[[Any], Any] | None = None,
) -> Any:
    """Take the first non-empty alias and reject contradictory duplicates."""

    present = [value[field] for field in fields if value.get(field) not in (None, "")]
    if not present:
        return default
    normalizer = normalize or (lambda item: item)
    normalized = [normalizer(item) for item in present]
    if any(item != normalized[0] for item in normalized[1:]):
        raise ValueError(f"conflicting aliases for {field_name}")
    return present[0]


def _decimal(value: Any, *, field_name: str, default: Decimal | None = None) -> Decimal:
    if value is None or value == "":
        if default is not None:
            return default
        raise ValueError(f"{field_name} is required")
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a finite decimal")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a finite decimal") from exc
    if not result.is_finite():
        raise ValueError(f"{field_name} must be a finite decimal")
    return result


def _nonnegative(value: Any, *, field_name: str, default: Decimal | None = None) -> Decimal:
    result = _decimal(value, field_name=field_name, default=default)
    if result < 0:
        raise ValueError(f"{field_name} must not be negative")
    return result


def _positive(value: Any, *, field_name: str) -> Decimal:
    result = _decimal(value, field_name=field_name)
    if result <= 0:
        raise ValueError(f"{field_name} must be greater than zero")
    return result


def _decimal_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    # Fixed notation is readable for kitchen-scale values, but blindly
    # formatting an extreme exponent can allocate gigabytes of zeroes.
    if value.adjusted() > 64 or value.as_tuple().exponent < -64:
        return str(value)
    return format(value, "f")


def _date_value(value: Any, *, field_name: str) -> date | datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (date, datetime)):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        # datetime.fromisoformat also accepts a date in current Python, but
        # preserving date values keeps JSON output compact and predictable.
        if "T" in text or " " in text:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO date or datetime") from exc


def _date_text(value: date | datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _canonical_unit(value: Any) -> str:
    text = shared_canonical_unit(str(value or "each")) or "each"
    # Container counts are interchangeable only with spelling variants of the
    # same container.  A bottle on hand must not satisfy one requested can or
    # an arbitrary retail pack without package-size evidence.
    aliases = {
        "gram": "g", "grams": "g", "kilogram": "kg", "kilograms": "kg",
        "ounce": "oz", "ounces": "oz", "pound": "lb", "pounds": "lb",
        "ea": "each", "ct": "each", "count": "each", "piece": "each", "pieces": "each",
        "package": "pack", "packages": "pack",
        "bottles": "bottle",
        "cans": "can",
        "bunches": "bunch",
        "bags": "bag",
        "boxes": "box",
        "cases": "case",
        "oz.": "oz", "lb.": "lb", "lbs.": "lb",
    }
    return aliases.get(text, text)


_CONTAINER_UNITS = frozenset({"pack", "bottle", "can", "bunch", "bag", "box", "case"})
_KNOWN_UNITS = frozenset({
    *MASS_TO_G,
    *VOLUME_TO_ML,
    *COUNT_UNITS,
    "each",
    *_CONTAINER_UNITS,
})


def _convert(value: Decimal, from_unit: str, to_unit: str) -> Decimal | None:
    source = _canonical_unit(from_unit)
    target = _canonical_unit(to_unit)
    if source == target:
        return value
    if source in _CONTAINER_UNITS or target in _CONTAINER_UNITS:
        return None
    # Share conversion rules with the planner.
    return convert_quantity(value, source, target)


def _as_of_key(value: date | datetime | None) -> tuple[int, datetime]:
    # ``None`` is sorted after dated lots: stock without an expiry is not
    # accidentally consumed before food with a known expiry.
    if value is None:
        return (1, datetime.max)
    if not isinstance(value, datetime):
        value = datetime.combine(value, datetime.min.time())
    elif value.tzinfo is not None and value.utcoffset() is not None:
        # ISO strings sort by their displayed wall time, not by the represented
        # instant. Normalize aware timestamps before applying FEFO.
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return (0, value)


def _effective_as_of(value: date | datetime | None) -> date | datetime:
    """Use today's local date unless a historical audit cutoff is supplied."""

    return date.today() if value is None else value


def _expiry_before(value: date | datetime, cutoff: date | datetime) -> bool:
    """Compare date and datetime values without Python's mixed-type error."""

    if isinstance(value, datetime) and isinstance(cutoff, date) and not isinstance(cutoff, datetime):
        cutoff = datetime.combine(cutoff, datetime.min.time(), tzinfo=value.tzinfo)
    elif isinstance(cutoff, datetime) and isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, datetime.min.time(), tzinfo=cutoff.tzinfo)
    try:
        return value < cutoff
    except TypeError:
        # Ambiguous timestamp comparisons fail closed for procurement: stock
        # that cannot be proven usable must not suppress a purchase.
        return True


@dataclass(frozen=True, slots=True, init=False)
class InventoryLot:
    """One physical inventory lot.

    ``on_hand`` is the physical quantity, while ``reserved`` is a portion
    that cannot be allocated to a new demand.  ``available`` is derived as
    ``on_hand - reserved``.  ``item_id`` is a canonical ingredient/SKU key,
    not a display name.
    """

    item_id: str
    on_hand: Decimal
    reserved: Decimal
    unit: str
    expiry: date | datetime | None
    location: str
    source: str
    lot_id: str | None
    received_at: date | datetime | None
    metadata: Mapping[str, Any]

    def __init__(
        self,
        item_id: Any = None,
        on_hand: Any = None,
        reserved: Any = None,
        expiry: Any = None,
        location: Any = None,
        source: Any = None,
        unit: Any = "each",
        lot_id: Any = None,
        received_at: Any = None,
        metadata: Mapping[str, Any] | None = None,
        *,
        ingredient: Any = None,
        canonical_id: Any = None,
        quantity: Any = None,
        qty: Any = None,
        uom: Any = None,
        expires_at: Any = None,
        use_by: Any = None,
    ) -> None:
        aliases = [value for value in (ingredient, canonical_id) if value not in (None, "")]
        if item_id in (None, ""):
            item_id = aliases[0] if aliases else None
        elif aliases and any(str(value).strip() != str(item_id).strip() for value in aliases):
            raise TypeError("item_id, ingredient, and canonical_id refer to different values")
        item_text = str(item_id or "").strip()
        if not item_text:
            raise ValueError("item_id is required")
        if on_hand is None:
            on_hand = quantity if quantity is not None else qty
        # A concise positional spelling, ``InventoryLot(item, amount, unit)``,
        # is common in importers.  Preserve the explicit field order while
        # accepting it when the third argument is recognizably a unit.
        if (
            isinstance(reserved, str)
            and unit in (None, "each")
            and _canonical_unit(reserved) in _KNOWN_UNITS
        ):
            unit, reserved = reserved, None
        parsed_on_hand = _nonnegative(on_hand, field_name="on_hand")
        parsed_reserved = _nonnegative(reserved, field_name="reserved", default=Decimal("0"))
        if parsed_reserved > parsed_on_hand:
            raise ValueError("reserved cannot exceed on_hand")
        parsed_unit = _canonical_unit(uom if uom is not None else unit)
        if not parsed_unit:
            raise ValueError("unit is required")
        parsed_expiry = _date_value(expiry if expiry is not None else (expires_at if expires_at is not None else use_by), field_name="expiry")
        parsed_received = _date_value(received_at, field_name="received_at")
        if metadata is None:
            parsed_metadata: Mapping[str, Any] = {}
        elif isinstance(metadata, Mapping):
            parsed_metadata = dict(metadata)
        else:
            raise TypeError("metadata must be a mapping")
        object.__setattr__(self, "item_id", item_text)
        object.__setattr__(self, "on_hand", parsed_on_hand)
        object.__setattr__(self, "reserved", parsed_reserved)
        object.__setattr__(self, "unit", parsed_unit)
        object.__setattr__(self, "expiry", parsed_expiry)
        object.__setattr__(self, "location", str(location or "").strip())
        object.__setattr__(self, "source", str(source or "").strip())
        object.__setattr__(self, "lot_id", None if lot_id in (None, "") else str(lot_id).strip())
        object.__setattr__(self, "received_at", parsed_received)
        object.__setattr__(self, "metadata", parsed_metadata)

    @property
    def ingredient(self) -> str:
        return self.item_id

    @property
    def quantity(self) -> Decimal:
        return self.on_hand

    @property
    def available(self) -> Decimal:
        return self.on_hand - self.reserved

    def to_dict(self) -> dict[str, Any]:
        return {
            "lot_id": self.lot_id,
            "item_id": self.item_id,
            "on_hand": _decimal_text(self.on_hand),
            "reserved": _decimal_text(self.reserved),
            "unit": self.unit,
            "expiry": _date_text(self.expiry),
            "location": self.location,
            "source": self.source,
            "received_at": _date_text(self.received_at),
            "metadata": dict(self.metadata),
        }

    as_dict = to_dict
    to_mapping = to_dict

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | "InventoryLot") -> "InventoryLot":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise TypeError("inventory lot must be a mapping")
        raw = dict(value)
        return cls(
            item_id=_coalesced_alias(
                raw,
                ("item_id", "requirement_key", "ingredient", "canonical_id", "sku", "product_id", "name"),
                field_name="item_id",
                normalize=lambda item: str(item).strip().casefold(),
            ),
            on_hand=_coalesced_alias(
                raw,
                ("on_hand", "quantity", "qty"),
                field_name="on_hand",
                normalize=lambda item: _decimal(item, field_name="on_hand"),
            ),
            reserved=_coalesced_alias(
                raw,
                ("reserved", "allocated"),
                field_name="reserved",
                normalize=lambda item: _decimal(item, field_name="reserved"),
            ),
            unit=_coalesced_alias(
                raw,
                ("unit", "uom"),
                field_name="unit",
                default="each",
                normalize=_canonical_unit,
            ),
            expiry=_coalesced_alias(
                raw,
                ("expiry", "expires_at", "use_by"),
                field_name="expiry",
                normalize=lambda item: _date_value(item, field_name="expiry"),
            ),
            location=raw.get("location"),
            source=raw.get("source"),
            lot_id=_coalesced_alias(
                raw,
                ("lot_id", "lot", "id"),
                field_name="lot_id",
                normalize=lambda item: str(item).strip(),
            ),
            received_at=raw.get("received_at"),
            metadata=raw.get("metadata", {}),
        )

    from_dict = from_mapping


@dataclass(frozen=True, slots=True)
class ReorderSuggestion:
    """Deterministic replenishment recommendation for one item."""

    item_id: str
    quantity: Decimal
    unit: str
    available: Decimal
    par_level: Decimal
    safety_stock: Decimal
    moq: Decimal
    target: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "quantity": _decimal_text(self.quantity),
            "unit": self.unit,
            "available": _decimal_text(self.available),
            "par_level": _decimal_text(self.par_level),
            "safety_stock": _decimal_text(self.safety_stock),
            "moq": _decimal_text(self.moq),
            "target": _decimal_text(self.target),
        }

    as_dict = to_dict

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]


@dataclass(frozen=True, slots=True)
class ConsumptionResult:
    """The auditable result of one FEFO deduction."""

    item_id: str
    requested: Decimal
    consumed: Decimal
    shortfall: Decimal
    unit: str
    allocations: tuple[Mapping[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "requested": _decimal_text(self.requested),
            "consumed": _decimal_text(self.consumed),
            "shortfall": _decimal_text(self.shortfall),
            "unit": self.unit,
            "allocations": [dict(row) for row in self.allocations],
        }

    as_dict = to_dict

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]


class InventoryLedger:
    """An in-memory lot ledger with atomic JSON persistence helpers."""

    def __init__(self, lots: Iterable[InventoryLot | Mapping[str, Any]] | None = None) -> None:
        self._lock = threading.RLock()
        self._lots: dict[str, InventoryLot] = {}
        for lot in lots or ():
            self.add_lot(lot)

    @property
    def lots(self) -> tuple[InventoryLot, ...]:
        with self._lock:
            return tuple(self._lots.values())

    def __iter__(self) -> Iterator[InventoryLot]:
        return iter(self.lots)

    def __len__(self) -> int:
        return len(self._lots)

    def _assigned_lot(self, lot: InventoryLot) -> InventoryLot:
        if lot.lot_id:
            if lot.lot_id in self._lots:
                raise ValueError(f"duplicate lot_id: {lot.lot_id}")
            return lot
        index = 1
        while f"lot-{index}" in self._lots:
            index += 1
        return replace(lot, lot_id=f"lot-{index}")

    def add_lot(self, lot: InventoryLot | Mapping[str, Any]) -> InventoryLot:
        parsed = InventoryLot.from_mapping(lot)
        with self._lock:
            parsed = self._assigned_lot(parsed)
            self._lots[parsed.lot_id or ""] = parsed
            return parsed

    append = add_lot

    def get_lot(self, lot_id: str) -> InventoryLot:
        try:
            return self._lots[str(lot_id)]
        except KeyError as exc:
            raise KeyError(f"unknown lot_id: {lot_id}") from exc

    def update_lot(self, lot_id: str, lot: InventoryLot | Mapping[str, Any] | None = None, **changes: Any) -> InventoryLot:
        """Replace one lot after validating its complete physical state."""

        with self._lock:
            current = self.get_lot(lot_id)
            if lot is not None and changes:
                raise TypeError("provide either lot or field changes, not both")
            if lot is None:
                data = current.to_dict()
                data.update(changes)
                data["lot_id"] = current.lot_id
                replacement = InventoryLot.from_mapping(data)
            else:
                replacement = InventoryLot.from_mapping(lot)
                if replacement.lot_id not in (None, current.lot_id):
                    raise ValueError("updated lot_id must match the existing lot")
                replacement = replace(replacement, lot_id=current.lot_id)
            self._lots[current.lot_id or ""] = replacement
            return replacement

    update = update_lot

    def remove_lot(self, lot_id: str) -> InventoryLot:
        with self._lock:
            try:
                return self._lots.pop(str(lot_id))
            except KeyError as exc:
                raise KeyError(f"unknown lot_id: {lot_id}") from exc

    def _matching_lots(
        self,
        item_id: str,
        *,
        location: str | None = None,
        as_of: date | datetime | None = None,
        include_expired: bool = False,
    ) -> list[InventoryLot]:
        item_key = str(item_id).strip().casefold()
        location_key = None if location is None else str(location).strip().casefold()
        rows: list[InventoryLot] = []
        for lot in self._lots.values():
            if lot.item_id.casefold() != item_key or lot.available <= 0:
                continue
            if location_key is not None and lot.location.casefold() != location_key:
                continue
            if not include_expired and as_of is not None and lot.expiry is not None and _expiry_before(lot.expiry, as_of):
                continue
            if as_of is not None and lot.received_at is not None:
                if isinstance(as_of, date) and not isinstance(as_of, datetime):
                    received_date = (
                        lot.received_at.date()
                        if isinstance(lot.received_at, datetime) else lot.received_at
                    )
                    if received_date > as_of:
                        continue
                elif _expiry_before(as_of, lot.received_at):
                    continue
            rows.append(lot)
        return rows

    @staticmethod
    def _fefo_rows(rows: Iterable[InventoryLot]) -> list[InventoryLot]:
        rows = list(rows)
        for field in ("expiry", "received_at"):
            temporal_values = [getattr(row, field) for row in rows if getattr(row, field) is not None]
            has_aware = any(
                isinstance(value, datetime)
                and value.tzinfo is not None
                and value.utcoffset() is not None
                for value in temporal_values
            )
            has_unzoned = any(
                not isinstance(value, datetime)
                or value.tzinfo is None
                or value.utcoffset() is None
                for value in temporal_values
            )
            if has_aware and has_unzoned:
                raise ValueError(
                    f"cannot apply FEFO with mixed timezone-aware and unzoned {field} values"
                )
        rows.sort(key=lambda row: (_as_of_key(row.expiry), _as_of_key(row.received_at), row.lot_id or ""))
        return rows

    def available_quantity(
        self,
        item_id: str,
        unit: str | None = None,
        *,
        location: str | None = None,
        as_of: date | datetime | None = None,
        include_expired: bool = False,
    ) -> Decimal:
        total = Decimal("0")
        effective_as_of = _effective_as_of(as_of)
        with self._lock:
            rows = self._matching_lots(item_id, location=location, as_of=effective_as_of, include_expired=include_expired)
            target_unit = _canonical_unit(unit) if unit is not None else (rows[0].unit if rows else "each")
            for lot in rows:
                converted = _convert(lot.available, lot.unit, target_unit)
                if converted is not None:
                    total += converted
        return total

    def _allocate(
        self,
        item_id: str,
        requested: Decimal,
        unit: str,
        *,
        location: str | None,
        as_of: date | datetime | None,
        include_expired: bool,
    ) -> tuple[list[tuple[InventoryLot, Decimal]], Decimal]:
        remaining = requested
        allocations: list[tuple[InventoryLot, Decimal]] = []
        matching = self._matching_lots(
            item_id,
            location=location,
            as_of=as_of,
            include_expired=include_expired,
        )
        compatible = [
            lot for lot in matching
            if _convert(requested, unit, lot.unit) is not None
        ]
        for lot in self._fefo_rows(compatible):
            needed_in_lot = _convert(remaining, unit, lot.unit)
            assert needed_in_lot is not None
            take = min(needed_in_lot, lot.available)
            if take <= 0:
                continue
            allocations.append((lot, take))
            remaining -= _convert(take, lot.unit, unit) or Decimal("0")
            if remaining <= 0:
                break
        return allocations, max(remaining, Decimal("0"))

    def consume(
        self,
        item_id: str,
        quantity: Any,
        unit: str | None = None,
        *,
        location: str | None = None,
        as_of: date | datetime | None = None,
        include_expired: bool = False,
        allow_partial: bool = False,
    ) -> ConsumptionResult:
        """Deduct demand using FEFO (earliest expiry, then receipt, then ID).

        The operation is transactional: when ``allow_partial`` is false, an
        insufficient request leaves every lot untouched and raises
        :class:`InsufficientInventoryError`.  Unless ``as_of`` is supplied,
        today's local date is used and lots already past ``expiry`` are not
        consumable.
        """

        item_text = str(item_id or "").strip()
        if not item_text:
            raise ValueError("item_id is required")
        requested = _positive(quantity, field_name="quantity")
        effective_as_of = _effective_as_of(as_of)
        with self._lock:
            rows = self._matching_lots(item_text, location=location, as_of=effective_as_of, include_expired=include_expired)
            target_unit = _canonical_unit(unit) if unit is not None else (rows[0].unit if rows else "each")
            allocations, shortfall = self._allocate(
                item_text, requested, target_unit, location=location, as_of=effective_as_of, include_expired=include_expired
            )
            if shortfall > 0 and not allow_partial:
                available = requested - shortfall
                raise InsufficientInventoryError(item_text, requested, available, target_unit)
            for lot, taken in allocations:
                self._lots[lot.lot_id or ""] = replace(lot, on_hand=lot.on_hand - taken)
            consumed = requested - shortfall
            rows = tuple(
                {
                    "lot_id": lot.lot_id,
                    "item_id": lot.item_id,
                    "quantity": _decimal_text(taken),
                    "unit": lot.unit,
                    "expiry": _date_text(lot.expiry),
                    "location": lot.location,
                    "source": lot.source,
                    "received_at": _date_text(lot.received_at),
                }
                for lot, taken in allocations
            )
            return ConsumptionResult(item_text, requested, consumed, shortfall, target_unit, rows)

    def consume_any(
        self,
        item_ids: Iterable[str],
        quantity: Any,
        unit: str | None = None,
        *,
        location: str | None = None,
        as_of: date | datetime | None = None,
        include_expired: bool = False,
        allow_partial: bool = False,
    ) -> ConsumptionResult:
        """Deduct one demand from an explicit identity set in global FEFO order."""

        if isinstance(item_ids, (str, bytes, bytearray)):
            raise TypeError("item_ids must be an iterable of identity strings")
        identities: list[str] = []
        seen: set[str] = set()
        for value in item_ids:
            item_id = str(value or "").strip()
            if not item_id:
                raise ValueError("item_ids must not contain empty identities")
            key = item_id.casefold()
            if key not in seen:
                seen.add(key)
                identities.append(item_id)
        if not identities:
            raise ValueError("item_ids must not be empty")
        requested = _positive(quantity, field_name="quantity")
        effective_as_of = _effective_as_of(as_of)
        with self._lock:
            matching_by_lot: dict[str, InventoryLot] = {}
            for item_id in identities:
                for lot in self._matching_lots(
                    item_id,
                    location=location,
                    as_of=effective_as_of,
                    include_expired=include_expired,
                ):
                    matching_by_lot[lot.lot_id or ""] = lot
            matching = list(matching_by_lot.values())
            target_unit = _canonical_unit(unit) if unit is not None else (matching[0].unit if matching else "each")
            compatible = [
                lot for lot in matching
                if _convert(requested, target_unit, lot.unit) is not None
            ]
            remaining = requested
            allocations: list[tuple[InventoryLot, Decimal]] = []
            for lot in self._fefo_rows(compatible):
                needed_in_lot = _convert(remaining, target_unit, lot.unit)
                assert needed_in_lot is not None
                take = min(needed_in_lot, lot.available)
                if take <= 0:
                    continue
                allocations.append((lot, take))
                remaining -= _convert(take, lot.unit, target_unit) or Decimal("0")
                if remaining <= 0:
                    break
            shortfall = max(remaining, Decimal("0"))
            if shortfall > 0 and not allow_partial:
                raise InsufficientInventoryError("|".join(identities), requested, requested - shortfall, target_unit)
            for lot, taken in allocations:
                self._lots[lot.lot_id or ""] = replace(lot, on_hand=lot.on_hand - taken)
            allocation_rows = tuple(
                {
                    "lot_id": lot.lot_id,
                    "item_id": lot.item_id,
                    "quantity": _decimal_text(taken),
                    "unit": lot.unit,
                    "expiry": _date_text(lot.expiry),
                    "location": lot.location,
                    "source": lot.source,
                    "received_at": _date_text(lot.received_at),
                }
                for lot, taken in allocations
            )
            return ConsumptionResult(
                "|".join(identities),
                requested,
                requested - shortfall,
                shortfall,
                target_unit,
                allocation_rows,
            )

    def _demand_fields(self, demand: Any) -> tuple[str, Decimal, str]:
        if isinstance(demand, Mapping):
            item = demand.get("item_id", demand.get("ingredient", demand.get("canonical_id", demand.get("name"))))
            raw_quantity = demand.get("quantity", demand.get("amount", demand.get("value")))
            raw_unit = demand.get("unit", demand.get("uom"))
            if isinstance(raw_quantity, Mapping):
                raw_unit = raw_unit or raw_quantity.get("unit")
                raw_quantity = raw_quantity.get("quantity", raw_quantity.get("value", raw_quantity.get("amount")))
        else:
            item = getattr(demand, "item_id", getattr(demand, "ingredient", getattr(demand, "name", None)))
            raw_quantity = getattr(demand, "quantity", getattr(demand, "amount", getattr(demand, "value", None)))
            raw_unit = getattr(demand, "unit", getattr(demand, "uom", None))
            if hasattr(raw_quantity, "quantity"):
                raw_unit = raw_unit or getattr(raw_quantity, "unit", None)
                raw_quantity = getattr(raw_quantity, "quantity")
            elif isinstance(raw_quantity, Mapping):
                raw_unit = raw_unit or raw_quantity.get("unit")
                raw_quantity = raw_quantity.get("quantity", raw_quantity.get("value", raw_quantity.get("amount")))
        if item in (None, ""):
            raise ValueError("demand is missing item_id/ingredient")
        if raw_quantity is None:
            raise ValueError("demand is missing quantity")
        return str(item).strip(), _positive(raw_quantity, field_name="quantity"), _canonical_unit(raw_unit or "each")

    def deduct_demand(self, demand: Any, **kwargs: Any) -> ConsumptionResult:
        item_id, quantity, unit = self._demand_fields(demand)
        return self.consume(item_id, quantity, unit, **kwargs)

    consume_demand = deduct_demand

    def deduct_demands(self, demands: Iterable[Any], **kwargs: Any) -> list[ConsumptionResult]:
        # Resolve all allocations first, so a failed later demand does not
        # leave a half-consumed basket.  The public single-demand operation
        # remains the convenient path for interactive use.
        parsed = [self._demand_fields(item) for item in demands]
        results: list[ConsumptionResult] = []
        with self._lock:
            snapshots = dict(self._lots)
            try:
                for item_id, quantity, unit in parsed:
                    results.append(self.consume(item_id, quantity, unit, **kwargs))
            except Exception:
                self._lots = snapshots
                raise
        return results

    consume_demands = deduct_demands

    def reorder_suggestions(
        self,
        policies: Mapping[str, Mapping[str, Any]] | Iterable[Mapping[str, Any]],
        *,
        as_of: date | datetime | None = None,
        include_expired: bool = False,
    ) -> list[ReorderSuggestion]:
        if isinstance(policies, Mapping):
            rows = []
            for item_id, policy in policies.items():
                if not isinstance(policy, Mapping):
                    raise TypeError(f"reorder policy for {item_id} must be a mapping")
                row = dict(policy)
                row.setdefault("item_id", item_id)
                rows.append(row)
        else:
            rows = list(policies)
        suggestions: list[ReorderSuggestion] = []
        effective_as_of = _effective_as_of(as_of)
        for index, policy in enumerate(rows):
            if not isinstance(policy, Mapping):
                raise TypeError(f"reorder policy {index + 1} must be a mapping")
            item_id = str(policy.get("item_id", policy.get("ingredient", policy.get("canonical_id", "")))).strip()
            if not item_id:
                raise ValueError(f"reorder policy {index + 1} is missing item_id")
            raw_unit = policy.get("unit", policy.get("uom"))
            if raw_unit is None:
                existing = self._matching_lots(item_id, as_of=effective_as_of, include_expired=include_expired)
                raw_unit = existing[0].unit if existing else "each"
            unit = _canonical_unit(raw_unit)
            par = _nonnegative(policy.get("par_level", policy.get("par", 0)), field_name="par_level")
            safety = _nonnegative(policy.get("safety_stock", policy.get("safety", 0)), field_name="safety_stock")
            moq = _positive(policy.get("moq", policy.get("minimum_order_quantity", 1)), field_name="moq")
            available = self.available_quantity(item_id, unit, as_of=effective_as_of, include_expired=include_expired)
            target = par + safety
            deficit = target - available
            if deficit <= 0:
                quantity = Decimal("0")
            else:
                quantity = (deficit / moq).to_integral_value(rounding=ROUND_CEILING) * moq
            suggestions.append(ReorderSuggestion(item_id, quantity, unit, available, par, safety, moq, target))
        return suggestions

    suggest_reorders = reorder_suggestions

    def to_dict(self) -> dict[str, Any]:
        return {"version": INVENTORY_SCHEMA_VERSION, "lots": [lot.to_dict() for lot in self.lots]}

    as_dict = to_dict

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, indent=indent, separators=None if indent else (",", ":"))

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | Sequence[Mapping[str, Any]] | "InventoryLedger") -> "InventoryLedger":
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            version = value.get("version", INVENTORY_SCHEMA_VERSION)
            if str(version) != INVENTORY_SCHEMA_VERSION:
                raise ValueError(f"unsupported inventory schema version: {version}")
            rows = value.get("lots", value.get("items", ()))
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            rows = value
        else:
            raise TypeError("inventory ledger must be a mapping or sequence")
        if not isinstance(rows, Sequence) and not isinstance(rows, Iterable):
            raise TypeError("inventory lots must be a sequence")
        return cls(InventoryLot.from_mapping(row) for row in rows)

    from_dict = from_mapping

    @classmethod
    def from_json(cls, text: str) -> "InventoryLedger":
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError("invalid inventory JSON") from exc
        return cls.from_mapping(value)

    @classmethod
    def load(cls, path: str | Path) -> "InventoryLedger":
        destination = Path(path)
        with exclusive_file_lock(destination):
            try:
                text = destination.read_text(encoding="utf-8")
            except FileNotFoundError:
                return cls()
        return cls.from_json(text)

    def save(self, path: str | Path, *, indent: int | None = None) -> None:
        destination = Path(path)
        with exclusive_file_lock(destination):
            atomic_write_text(destination, self.to_json(indent=indent))

    @classmethod
    def append_atomic(cls, path: str | Path, lot: InventoryLot | Mapping[str, Any], *, indent: int | None = None) -> InventoryLot:
        destination = Path(path)
        with exclusive_file_lock(destination):
            try:
                ledger = cls.from_json(destination.read_text(encoding="utf-8"))
            except FileNotFoundError:
                ledger = cls()
            parsed = ledger.add_lot(lot)
            atomic_write_text(destination, ledger.to_json(indent=indent))
            return parsed

    append_file = append_atomic
    append_to_file = append_atomic

    @classmethod
    def update_atomic(
        cls,
        path: str | Path,
        lot_id: str,
        lot: InventoryLot | Mapping[str, Any] | None = None,
        *,
        indent: int | None = None,
        **changes: Any,
    ) -> InventoryLot:
        destination = Path(path)
        with exclusive_file_lock(destination):
            try:
                ledger = cls.from_json(destination.read_text(encoding="utf-8"))
            except FileNotFoundError:
                raise FileNotFoundError(destination) from None
            updated = ledger.update_lot(lot_id, lot, **changes)
            atomic_write_text(destination, ledger.to_json(indent=indent))
            return updated

    update_file = update_atomic
    update_to_file = update_atomic


__all__ = [
    "INVENTORY_SCHEMA_VERSION",
    "ConsumptionResult",
    "InsufficientInventoryError",
    "InventoryLedger",
    "InventoryLot",
    "ReorderSuggestion",
]
