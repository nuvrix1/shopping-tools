"""Project usable kitchen inventory into the remaining purchase demand.

This bridge deliberately stays independent of the marketplace planner.  It
works on a request-local copy of an :class:`InventoryLedger`, applies only
explicit scalar cooking demand, and returns an audit document whose quantities
are decimal strings.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping

from .inventory import InventoryLedger
from .units import COUNT_UNITS, MASS_TO_G, VOLUME_TO_ML, canonical_unit, convert_quantity


_STRICT_UNIT_ALIASES = {
    "ea": "each", "ct": "each", "count": "each", "piece": "each", "pieces": "each",
    "package": "pack", "packages": "pack",
    "bottles": "bottle",
    "cans": "can",
    "bunches": "bunch",
    "bags": "bag",
    "boxes": "box",
    "cases": "case",
}
_CONTAINER_UNITS = frozenset({"pack", "bottle", "can", "bunch", "bag", "box", "case"})


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or isinstance(value, (Mapping, list, tuple, set)):
        return None
    try:
        if isinstance(value, Decimal):
            parsed = value
        elif isinstance(value, float):
            # Upstream recipe aggregation currently uses floats.  Keep their
            # useful significant digits without preserving binary tails such
            # as 0.1 + 0.2 == 0.30000000000000004.
            parsed = Decimal(format(value, ".15g"))
        else:
            parsed = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _decimal_text(value: Decimal) -> str:
    if value == 0:
        return "0"
    normalized = value.normalize()
    if normalized.adjusted() > 64 or normalized.as_tuple().exponent < -64:
        return str(normalized)
    return format(normalized, "f")


def _clamp_residual(value: Decimal, requested: Decimal) -> Decimal:
    tolerance = abs(requested) * Decimal("1e-12")
    return Decimal("0") if abs(value) <= tolerance else value


def _as_of_value(value: date | datetime | str | None) -> date | datetime:
    if value is None:
        return date.today()
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return value
    text = str(value).strip()
    try:
        if "T" in text or " " in text:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("as_of must be an ISO date or datetime") from exc


def _inventory_unit(unit: str) -> str:
    """Mirror inventory's strict identity for counts and containers."""

    normalized = canonical_unit(unit) or unit.strip().casefold()
    if normalized in _STRICT_UNIT_ALIASES:
        return _STRICT_UNIT_ALIASES[normalized]
    if normalized in COUNT_UNITS and COUNT_UNITS[normalized] == "each":
        return COUNT_UNITS[normalized]
    return normalized


def _convert(value: Decimal, from_unit: str, to_unit: str) -> Decimal | None:
    source = _inventory_unit(from_unit)
    target = _inventory_unit(to_unit)
    if source == target:
        return value
    if source in _CONTAINER_UNITS or target in _CONTAINER_UNITS:
        return None
    return convert_quantity(value, source, target)


def _unit_pool(unit: str) -> str:
    normalized = _inventory_unit(unit)
    if normalized in MASS_TO_G:
        return "mass"
    if normalized in VOLUME_TO_ML:
        return "volume"
    if normalized == "each":
        return "each"
    return f"unit:{normalized}"


def _pool_unit(pool: str) -> str:
    if pool == "mass":
        return "g"
    if pool == "volume":
        return "ml"
    if pool == "each":
        return "each"
    return pool.removeprefix("unit:")


def _not_applied_reason(item: Mapping[str, Any]) -> str | None:
    raw_quantity = item.get("demand_quantity")
    raw_unit = item.get("demand_unit")
    if raw_quantity in (None, ""):
        if item.get("demands"):
            return "mixed_demand"
        return "bare_package_quantity"
    if isinstance(raw_quantity, (Mapping, list, tuple, set)) or isinstance(raw_quantity, bool):
        return "non_scalar_demand"
    if not isinstance(raw_unit, str) or not raw_unit.strip():
        return "missing_demand_unit"
    quantity = _decimal(raw_quantity)
    if quantity is None or quantity <= 0:
        return "invalid_demand_quantity"
    details = item.get("demands")
    if details:
        if not isinstance(details, (list, tuple)):
            return "invalid_demand_details"
        grouped: dict[str, list[tuple[Decimal, bool]]] = {}
        for detail in details:
            if not isinstance(detail, Mapping):
                return "invalid_demand_details"
            detail_quantity = _decimal(detail.get("quantity"))
            detail_unit = detail.get("unit")
            if detail_quantity is None or detail_quantity <= 0 or not isinstance(detail_unit, str) or not detail_unit.strip():
                return "invalid_demand_details"
            unit_key = _inventory_unit(detail_unit)
            grouped.setdefault(unit_key, []).append((
                detail_quantity,
                str(detail.get("merge_mode") or "") == "max_container",
            ))
        aggregate = Decimal("0")
        for unit_key, values in grouped.items():
            group_quantity = max(value for value, _is_max in values) if all(
                is_max for _value, is_max in values
            ) else sum((value for value, _is_max in values), Decimal("0"))
            converted = _convert(group_quantity, unit_key, raw_unit)
            if converted is None:
                return "mixed_demand"
            aggregate += converted
        if _clamp_residual(aggregate - quantity, quantity) != 0:
            return "demand_detail_mismatch"
    return None


def _identity_candidates(item: Mapping[str, Any]) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    for basis, field in (("requirement_key", "requirement_key"), ("canonical_id", "canonical_id")):
        value = item.get(field)
        if not isinstance(value, str) or not value.strip():
            continue
        item_id = value.strip()
        identity = item_id.casefold()
        if identity in seen:
            continue
        seen.add(identity)
        candidates.append((basis, item_id))
    return candidates


def _positive_purchase_floor(item: Mapping[str, Any]) -> Decimal | None:
    floor = _decimal(item.get("purchase_quantity_floor"))
    return floor if floor is not None and floor > 0 else None


def _allocate_identity(
    ledger: InventoryLedger,
    *,
    basis: str,
    item_id: str,
    remaining: Decimal,
    unit: str,
    requested: Decimal,
    location: str | None,
    as_of: date | datetime,
) -> tuple[Decimal, dict[str, Any]]:
    result = ledger.consume(
        item_id,
        remaining,
        unit,
        location=location,
        as_of=as_of,
        allow_partial=True,
    )
    effective_remaining = _clamp_residual(result.shortfall, requested)
    effective_allocated = result.requested - effective_remaining
    return effective_remaining, {
        "basis": basis,
        "item_id": item_id,
        "requested_quantity": _decimal_text(result.requested),
        "allocated_quantity": _decimal_text(effective_allocated),
        "remaining_quantity": _decimal_text(effective_remaining),
        "unit": result.unit,
        "allocations": [{**dict(row), "match_basis": basis} for row in result.allocations],
    }


def _allocate_identities(
    ledger: InventoryLedger,
    *,
    identities: list[tuple[str, str]],
    remaining: Decimal,
    unit: str,
    requested: Decimal,
    location: str | None,
    as_of: date | datetime,
) -> tuple[Decimal, dict[str, Any]]:
    result = ledger.consume_any(
        [item_id for _basis, item_id in identities],
        remaining,
        unit,
        location=location,
        as_of=as_of,
        allow_partial=True,
    )
    effective_remaining = _clamp_residual(result.shortfall, requested)
    effective_allocated = result.requested - effective_remaining
    basis_by_id = {item_id.casefold(): basis for basis, item_id in identities}
    return effective_remaining, {
        "basis": "combined_identity_fefo",
        "item_id": "|".join(item_id for _basis, item_id in identities),
        "item_ids": [item_id for _basis, item_id in identities],
        "requested_quantity": _decimal_text(result.requested),
        "allocated_quantity": _decimal_text(effective_allocated),
        "remaining_quantity": _decimal_text(effective_remaining),
        "unit": result.unit,
        "allocations": [
            {
                **dict(row),
                "match_basis": basis_by_id.get(str(row.get("item_id") or "").casefold(), "explicit_identity"),
            }
            for row in result.allocations
        ],
    }


def apply_inventory_to_items(
    basket_items: Iterable[Mapping[str, Any]],
    ledger: InventoryLedger,
    *,
    as_of: date | datetime | str | None,
    location: str | None = None,
    snapshot_id: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return purchase items after request-local FEFO inventory allocation.

    ``requirement_key`` is the primary inventory identity.  A present
    ``canonical_id`` is the only fallback; names and descriptions are never
    guessed.  Bare package counts and non-scalar/mixed demands pass through
    unchanged with a ``not_applied`` audit row.
    """

    if not isinstance(ledger, InventoryLedger):
        raise TypeError("ledger must be an InventoryLedger")
    try:
        source_items = list(basket_items)
    except TypeError as exc:
        raise TypeError("basket_items must be an iterable of mappings") from exc
    for index, item in enumerate(source_items):
        if not isinstance(item, Mapping):
            raise TypeError(f"basket item {index + 1} must be a mapping")

    cutoff = _as_of_value(as_of)
    location_value = None if location is None else str(location).strip()
    working = InventoryLedger.from_mapping(deepcopy(ledger.to_dict()))
    adjusted_items: list[dict[str, Any]] = []
    audit_rows: list[dict[str, Any]] = []
    inventory_pool_users: dict[tuple[str, str], set[str]] = {}
    inventory_pool_keys: dict[tuple[str, str], str] = {}
    pool_by_item: dict[int, tuple[str, str]] = {}
    for index, source_item in enumerate(source_items):
        if _not_applied_reason(source_item) is not None:
            continue
        requirement_key = source_item.get("requirement_key")
        canonical_id = source_item.get("canonical_id")
        demand_unit = source_item.get("demand_unit")
        if not isinstance(requirement_key, str) or not requirement_key.strip():
            continue
        if not isinstance(canonical_id, str) or not canonical_id.strip():
            continue
        if not isinstance(demand_unit, str) or not demand_unit.strip():
            continue
        unit_pool = _unit_pool(demand_unit)
        pool = (requirement_key.strip().casefold(), unit_pool)
        inventory_pool_users.setdefault(pool, set()).add(canonical_id.strip())
        inventory_pool_keys.setdefault(pool, requirement_key.strip())
        pool_by_item[index] = pool

    shared_pools = {
        pool for pool, canonical_ids in inventory_pool_users.items()
        if len(canonical_ids) > 1
    }
    # Shared ingredient stock cannot be assigned greedily when several product
    # rows compete for it. Allocate each row's exact canonical/SKU stock first;
    # the shared pool is considered only for the remaining demand.
    canonical_previews: dict[int, tuple[Decimal, str, Decimal, list[dict[str, Any]]]] = {}
    residual_pool_demands: dict[tuple[str, str], Decimal] = {}
    residual_pool_users: dict[tuple[str, str], int] = {}
    for index, source_item in enumerate(source_items):
        pool = pool_by_item.get(index)
        if pool not in shared_pools:
            continue
        demand_unit = str(source_item["demand_unit"]).strip()
        requested = _decimal(source_item["demand_quantity"])
        assert requested is not None
        allocation_unit = _inventory_unit(demand_unit)
        remaining = requested
        checks: list[dict[str, Any]] = []
        requirement_key = str(source_item.get("requirement_key") or "").strip()
        canonical_id = str(source_item.get("canonical_id") or "").strip()
        if canonical_id and canonical_id.casefold() != requirement_key.casefold():
            remaining, check = _allocate_identity(
                working,
                basis="canonical_id",
                item_id=canonical_id,
                remaining=remaining,
                unit=allocation_unit,
                requested=requested,
                location=location_value,
                as_of=cutoff,
            )
            checks.append(check)
        canonical_previews[index] = (remaining, allocation_unit, requested, checks)
        remaining_for_pool = _convert(remaining, allocation_unit, _pool_unit(pool[1]))
        assert remaining_for_pool is not None
        if remaining_for_pool > 0:
            residual_pool_demands[pool] = residual_pool_demands.get(pool, Decimal("0")) + remaining_for_pool
            residual_pool_users[pool] = residual_pool_users.get(pool, 0) + 1

    ambiguous_pools: set[tuple[str, str]] = set()
    for pool in shared_pools:
        total_demand = residual_pool_demands.get(pool, Decimal("0"))
        if total_demand <= 0 or residual_pool_users.get(pool, 0) <= 1:
            continue
        available = working.available_quantity(
            inventory_pool_keys[pool],
            _pool_unit(pool[1]),
            location=location_value,
            as_of=cutoff,
        )
        residual = _clamp_residual(total_demand - available, total_demand)
        if available > 0 and residual > 0:
            ambiguous_pools.add(pool)

    for item_index, source_item in enumerate(source_items):
        item = deepcopy(dict(source_item))
        identities = _identity_candidates(item)
        requirement_key = str(item.get("requirement_key") or "").strip()
        item_pool = pool_by_item.get(item_index)
        shared_requirement_pool = bool(
            item_pool in ambiguous_pools
            and item_index in canonical_previews
            and canonical_previews[item_index][0] > 0
        )
        audit_row: dict[str, Any] = {
            "canonical_id": str(item.get("canonical_id") or ""),
            "requirement_key": str(item.get("requirement_key") or ""),
            "status": "not_applied",
            "reason": None,
            "identity_checks": [],
            "allocations": [],
            "shared_requirement_key_ignored": shared_requirement_pool,
        }
        reason = _not_applied_reason(item)
        if reason is None and not identities and item_index not in canonical_previews:
            reason = (
                "shared_inventory_allocation_ambiguous"
                if shared_requirement_pool else "missing_inventory_identity"
            )
        if reason is not None:
            audit_row["reason"] = reason
            adjusted_items.append(item)
            audit_rows.append(audit_row)
            continue

        demand_unit = str(item["demand_unit"]).strip()
        requested = _decimal(item["demand_quantity"])
        assert requested is not None  # Validated by _not_applied_reason.
        preview = canonical_previews.get(item_index)
        if preview is None:
            allocation_unit = _inventory_unit(demand_unit)
            remaining = _convert(requested, demand_unit, allocation_unit)
            checks: list[dict[str, Any]] = []
        else:
            remaining, allocation_unit, preview_requested, checks = preview
            assert preview_requested == requested
            identities = [] if shared_requirement_pool else [
                ("requirement_key", requirement_key),
            ]
        if remaining is None:
            audit_row["reason"] = "unsupported_demand_unit"
            adjusted_items.append(item)
            audit_rows.append(audit_row)
            continue

        total_requested_allocation = _convert(requested, demand_unit, allocation_unit)
        assert total_requested_allocation is not None
        if len(identities) > 1 and remaining > 0:
            remaining, check = _allocate_identities(
                working,
                identities=identities,
                remaining=remaining,
                unit=allocation_unit,
                requested=total_requested_allocation,
                location=location_value,
                as_of=cutoff,
            )
            checks.append(check)
            identities = []
        for basis, item_id in identities:
            if remaining <= 0:
                break
            remaining, check = _allocate_identity(
                working,
                basis=basis,
                item_id=item_id,
                remaining=remaining,
                unit=allocation_unit,
                requested=total_requested_allocation,
                location=location_value,
                as_of=cutoff,
            )
            checks.append(check)

        total_allocated = total_requested_allocation - remaining

        remaining_in_demand_unit = _convert(remaining, allocation_unit, demand_unit)
        allocated_in_demand_unit = _convert(total_allocated, allocation_unit, demand_unit)
        if remaining_in_demand_unit is None or allocated_in_demand_unit is None:
            # The normalization above proves this conversion pair, so reaching
            # this branch indicates an unsupported custom unit contract.
            audit_row["reason"] = "unsupported_demand_unit"
            adjusted_items.append(item)
            audit_rows.append(audit_row)
            continue

        audit_row.update({
            "requested_quantity": _decimal_text(requested),
            "requested_unit": demand_unit,
            "allocated_quantity": _decimal_text(allocated_in_demand_unit),
            "remaining_quantity": _decimal_text(remaining_in_demand_unit),
            "remaining_unit": demand_unit,
            "allocation_unit": allocation_unit,
            "identity_checks": checks,
            "allocations": [
                {
                    **allocation,
                    "match_basis": allocation.get("match_basis", check["basis"]),
                    "inventory_item_id": allocation.get("item_id", check["item_id"]),
                }
                for check in checks
                for allocation in check["allocations"]
            ],
        })
        if total_allocated <= 0:
            audit_row["status"] = "not_covered"
            audit_row["reason"] = (
                "shared_inventory_allocation_ambiguous"
                if shared_requirement_pool else "no_usable_inventory"
            )
            adjusted_items.append(item)
            audit_rows.append(audit_row)
            continue

        original_requested = item.get("requested_quantity")
        if _decimal(original_requested) is None:
            item["requested_quantity"] = _decimal_text(requested)
        else:
            item["requested_quantity"] = _decimal_text(_decimal(original_requested) or requested)
        item.setdefault("requested_unit", demand_unit)

        if remaining > 0:
            item["demand_quantity"] = _decimal_text(remaining_in_demand_unit)
            audit_row["status"] = "partially_covered"
            adjusted_items.append(item)
        else:
            audit_row["status"] = "fully_covered"
            floor = _positive_purchase_floor(item)
            if floor is not None:
                item.pop("demand_quantity", None)
                item.pop("demand_unit", None)
                item["quantity"] = _decimal_text(floor)
                item["purchase_quantity_floor"] = _decimal_text(floor)
                item["quantity_basis"] = "explicit_purchase_floor_after_inventory"
                adjusted_items.append(item)
                audit_row["purchase_quantity_floor"] = _decimal_text(floor)
        audit_rows.append(audit_row)

    status_counts: dict[str, int] = {}
    for row in audit_rows:
        status = str(row["status"])
        status_counts[status] = status_counts.get(status, 0) + 1
    audit = {
        "snapshot_id": None if snapshot_id is None else str(snapshot_id),
        "as_of": cutoff.isoformat(),
        "location": location_value,
        "input_item_count": len(source_items),
        "purchase_item_count": len(adjusted_items),
        "status_counts": status_counts,
        "items": audit_rows,
    }
    return adjusted_items, audit


__all__ = ["apply_inventory_to_items"]
