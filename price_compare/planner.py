"""Deterministic basket planning over explicitly matched offers.

The parser and matcher deliberately stop short of deciding that two products
are interchangeable.  This module therefore accepts only candidates supplied
by the caller (usually a reviewed ``matches.csv`` projection), enumerates the
bounded Cartesian product of those candidates, groups each assignment into one
order per merchant, and delegates all fee/tax/discount arithmetic to
``compare_plans``.

The public entry point is :func:`plan_basket`.  It returns the same plan
summary dictionaries produced by :func:`price_compare.engine.compare_plans`,
augmented with ``assignments``, ``stores`` and ``store_labels`` so a caller can
render the recommended shopping plan without reverse matching product names.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
from heapq import heappush, heapreplace
from itertools import islice, product
import math
import re
import time
from typing import Any, Callable, Iterable, Mapping, Sequence

from .additional_spend import normalize_additional_spend
from .engine import compare_plans, quote_basket
from .units import (
    COUNT_UNITS,
    MASS_TO_G,
    UNAVAILABLE_RE,
    VOLUME_TO_ML,
    canonical_unit,
    cents_to_dollars,
    convert_quantity,
    parse_decimal,
)


_DEFAULT_MATCH_STATUSES = frozenset({"confirmed", "candidate"})
_DISCRETE_ROUND_UP_SUFFIX = "_discrete_round_up"
_CANDIDATE_MINIMUM_SUFFIX = "_candidate_minimum"
_CONTAINER_PROXY_EXCLUDED_UNITS = frozenset()
_PROMOTION_NOT_MODELED_STATUS = "promotion_not_modeled"
_PROMOTION_NOT_MODELED_WARNING = (
    "Promotion requirements and tiers are unknown. Rankings reflect displayed prices only."
)
_PROMOTION_PAYMENT_SCOPE = (
    "unproven_for_final_payment_due_to_unmodeled_promotion_qualification_and_tiers; "
    "displayed_price_ranking_only"
)
_OUT_OF_STOCK = UNAVAILABLE_RE


class PlannerBudgetExceeded(ValueError):
    """Raised when exact search exhausts a declared time or structure budget."""


def _promotion_model_status(raw: Mapping[str, Any]) -> str:
    """Return the audit status without interpreting promotion eligibility."""

    explicit = str(raw.get("promotion_model_status") or "").strip()
    if explicit:
        return explicit
    if raw.get("promotion_evidence") or raw.get("promo_text") or raw.get("original_price") is not None:
        return _PROMOTION_NOT_MODELED_STATUS
    return "no_promotion_evidence"


def _deadline_guard(
    deadline: float | None,
    clock: Callable[[], float] | None,
) -> Callable[[str], None]:
    if deadline is None:
        return lambda _phase: None
    if isinstance(deadline, bool):
        raise ValueError("planner deadline must be a finite monotonic timestamp")
    try:
        cutoff = float(deadline)
    except (TypeError, ValueError):
        raise ValueError("planner deadline must be a finite monotonic timestamp") from None
    if not math.isfinite(cutoff):
        raise ValueError("planner deadline must be a finite monotonic timestamp")
    monotonic_clock = clock or time.monotonic
    if not callable(monotonic_clock):
        raise TypeError("planner clock must be callable")

    def check(phase: str) -> None:
        if monotonic_clock() >= cutoff:
            raise PlannerBudgetExceeded(
                f"Time limit reached during {phase}. Exact search stopped."
            )

    return check


@dataclass(frozen=True)
class _Item:
    canonical_id: str
    quantity: Any
    description: str | None
    overrides: Mapping[str, Any]


@dataclass(frozen=True)
class _Candidate:
    canonical_id: str
    merchant_id: str
    merchant: str
    platform: str
    raw: Mapping[str, Any]
    unit_price: Decimal
    offer_id: str
    order_group: str

    @property
    def sort_key(self) -> tuple[Any, ...]:
        return (
            self.unit_price,
            self.merchant_id,
            self.order_group,
            self.offer_id,
            str(self.raw.get("source_ref", "")),
            str(self.raw.get("description", self.raw.get("name", ""))),
        )


@dataclass(frozen=True)
class _ExactCandidateState:
    effective_quantity: Decimal
    quantity_source: str
    price_text: str
    gross_cents: int
    tax_code: str


@dataclass(frozen=True)
class _ExactOrderWitness:
    order_group: str
    indices: tuple[int, ...]
    selected: tuple[_Candidate, ...] | None
    state: tuple[tuple[str, int], ...]
    score: tuple[int, int]
    warnings: tuple[str, ...]
    scenario: Mapping[str, Any]


def _item_warning_label(item: _Item) -> str:
    return str(
        item.overrides.get("requested_name")
        or item.description
        or item.canonical_id
    )


def _slug(value: Any) -> str:
    text = str(value or "").strip().casefold()
    text = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return text or "unknown"


def _basket_item_rows(basket: Mapping[str, Any]) -> list[Any]:
    raw_items = basket.get("items")
    if raw_items is None:
        raw_items = basket.get("lines", ())
    if raw_items is None or raw_items == [] or raw_items == ():
        raw_items = basket.get("needs", ())
    if isinstance(raw_items, Mapping):
        normalized_items = []
        for key, value in raw_items.items():
            if isinstance(value, Mapping):
                row = dict(value)
                row.setdefault("canonical_id", key)
            else:
                row = {"canonical_id": key, "quantity": value}
            normalized_items.append(row)
        raw_items = normalized_items
    return list(raw_items or ())


def _items(basket: Mapping[str, Any]) -> list[_Item]:
    result: list[_Item] = []
    seen: set[str] = set()
    for index, raw in enumerate(_basket_item_rows(basket)):
        # Bridge the typed demand contract without making the planner depend
        # on its concrete class: any object exposing ``to_dict`` is accepted.
        if not isinstance(raw, Mapping) and callable(getattr(raw, "to_dict", None)):
            raw = raw.to_dict()
        if not isinstance(raw, Mapping):
            raise ValueError(f"basket item {index + 1} must be an object")
        raw = dict(raw)
        nested_quantity = raw.get("quantity")
        if isinstance(nested_quantity, Mapping):
            # IngredientNeed quantities describe cooking demand.  Keep one
            # checkout listing as the conservative default until a candidate
            # package proves how many units are needed.
            raw.setdefault("demand_quantity", nested_quantity.get("quantity", nested_quantity.get("value")))
            raw.setdefault("demand_unit", nested_quantity.get("unit"))
            raw["quantity"] = raw.get("purchase_quantity", 1)
            # Carry the typed need's provenance through the planner's
            # assignment/audit projection instead of reducing it to only a
            # scalar demand. These fields remain optional for legacy baskets.
            if raw.get("quantity_confidence") in (None, "") and raw.get("confidence") not in (None, ""):
                raw["quantity_confidence"] = raw.get("confidence")
        canonical_id = str(raw.get("canonical_id", raw.get("canonical", raw.get("id", "")))).strip()
        if not canonical_id:
            canonical_id = str(raw.get("ingredient", raw.get("name", ""))).strip()
        if not canonical_id:
            raise ValueError(f"basket item {index + 1} is missing canonical_id")
        if canonical_id in seen:
            raise ValueError(f"basket contains duplicate canonical_id: {canonical_id}")
        seen.add(canonical_id)
        quantity = parse_decimal(raw.get("quantity", 1))
        if quantity <= 0:
            raise ValueError(f"basket quantity must be positive for {canonical_id}")
        description = raw.get("description", raw.get("name"))
        result.append(_Item(canonical_id, quantity, str(description) if description is not None else None, raw))
    if not result:
        raise ValueError("basket has no items")
    return result


def _candidate_rows(candidates: Mapping[str, Any] | Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    if isinstance(candidates, Mapping):
        iterator = []
        for canonical_id, values in candidates.items():
            if isinstance(values, Mapping):
                values = [values]
            for value in values or ():
                if not isinstance(value, Mapping):
                    raise ValueError(f"candidate for {canonical_id} must be an object")
                row = dict(value)
                row.setdefault("canonical_id", canonical_id)
                iterator.append(row)
    else:
        iterator = list(candidates)
    for index, row in enumerate(iterator):
        if not isinstance(row, Mapping):
            raise ValueError(f"candidate {index + 1} must be an object")
        canonical_id = str(row.get("canonical_id", row.get("canonical", ""))).strip()
        if not canonical_id:
            raise ValueError(f"candidate {index + 1} is missing canonical_id")
        grouped.setdefault(canonical_id, []).append(row)
    return grouped


def _scenario_map(scenarios: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None) -> dict[str, Mapping[str, Any]]:
    if scenarios is None:
        return {}
    if isinstance(scenarios, Mapping):
        result = {}
        for key, value in scenarios.items():
            if not isinstance(value, Mapping):
                raise ValueError(f"scenario {key} must be an object")
            result[str(key)] = value
        return result
    result = {}
    for index, value in enumerate(scenarios):
        if not isinstance(value, Mapping):
            raise ValueError(f"scenario {index + 1} must be an object")
        scenario_id = value.get("id")
        if not scenario_id:
            raise ValueError(f"scenario {index + 1} is missing id")
        result[str(scenario_id)] = value
    return result


def _price(row: Mapping[str, Any], canonical_id: str) -> Decimal:
    value = row.get("unit_price")
    if value is None:
        value = row.get("current_price")
    if value is None:
        value = row.get("price")
    if value is None:
        raise ValueError(f"candidate {canonical_id} is missing explicit unit_price")
    try:
        price = parse_decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"candidate {canonical_id} has invalid unit_price: {value!r}") from exc
    if not price.is_finite() or price < 0:
        raise ValueError(f"candidate {canonical_id} has invalid unit_price: {value!r}")
    return price


def _merchant(row: Mapping[str, Any]) -> tuple[str, str, str]:
    merchant = str(row.get("merchant", row.get("store", ""))).strip()
    platform = str(row.get("platform", row.get("source", ""))).strip()
    identity = str(row.get("merchant_id", "")).strip() or (
        f"{platform}:{merchant}" if platform and merchant else merchant or platform
    )
    if not identity:
        raise ValueError("candidate is missing merchant or platform")
    return _slug(identity), merchant or identity, platform or "unknown"


def _prepare_candidates(
    canonical_id: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    allowed_match_statuses: frozenset[str],
    include_unavailable: bool,
) -> tuple[list[_Candidate], list[str]]:
    prepared: list[_Candidate] = []
    warnings: list[str] = []
    for index, raw in enumerate(rows):
        seller = str(raw.get("seller", "") or "").strip()
        fulfillment = str(raw.get("fulfillment", "") or "").casefold().strip()
        if seller or fulfillment in {"third_party", "marketplace"}:
            label = f" ({seller})" if seller else ""
            warnings.append(f"{canonical_id}: skipped third-party fulfillment candidate {index + 1}{label}")
            continue
        if raw.get("quarantine") or raw.get("low_confidence"):
            warnings.append(f"{canonical_id}: skipped unverified candidate {index + 1}")
            continue
        if raw.get("external_id_synthetic") is True:
            warnings.append(f"{canonical_id}: skipped synthetic external-id candidate {index + 1}")
            continue
        if raw.get("package_measure_semantics") == "conflict":
            warnings.append(
                f"{canonical_id}: skipped ambiguous price evidence candidate {index + 1} "
                "(package_total_conflicts_with_multiplier)"
            )
            continue
        parse_warnings = raw.get("parse_warnings", raw.get("warnings", ()))
        if parse_warnings:
            if isinstance(parse_warnings, str):
                parse_warnings = [parse_warnings]
            details = ", ".join(str(value) for value in parse_warnings)
            warnings.append(f"{canonical_id}: skipped ambiguous price evidence candidate {index + 1} ({details})")
            continue
        status = str(raw.get("match_status", raw.get("status", ""))).casefold().strip()
        if status and status not in allowed_match_statuses:
            warnings.append(f"{canonical_id}: skipped candidate {index + 1} with match_status={status}")
            continue
        availability = str(raw.get("availability", raw.get("stock_status", "")))
        if not include_unavailable and (
            raw.get("sold_out") is True
            or raw.get("available") is False
            or raw.get("in_stock") is False
            or _OUT_OF_STOCK.search(availability)
        ):
            warnings.append(f"{canonical_id}: skipped unavailable candidate {index + 1}")
            continue
        try:
            merchant_id, merchant, platform = _merchant(raw)
            unit_price = _price(raw, canonical_id)
        except ValueError as exc:
            warnings.append(str(exc))
            continue
        offer_id = str(raw.get("offer_id", raw.get("id", raw.get("source_ref", f"candidate_{index + 1}")))).strip()
        order_group = str(raw.get("order_group", merchant_id)).strip() or merchant_id
        prepared.append(_Candidate(canonical_id, merchant_id, merchant, platform, raw, unit_price, offer_id, order_group))
    # Source captures can repeat the same card verbatim.  Do not deduplicate on
    # offer id and sticker price alone: package evidence changes the required
    # purchase quantity, so two same-id rows can have different exact costs.
    unique: list[_Candidate] = []
    for candidate in prepared:
        if any(
            candidate.raw == existing.raw
            and candidate.merchant_id == existing.merchant_id
            and candidate.order_group == existing.order_group
            and candidate.offer_id == existing.offer_id
            and candidate.unit_price == existing.unit_price
            for existing in unique
        ):
            continue
        unique.append(candidate)
    return sorted(unique, key=lambda item: item.sort_key), warnings


def _scenario_for(candidate: _Candidate, scenario_map: Mapping[str, Mapping[str, Any]]) -> Mapping[str, Any]:
    raw = candidate.raw
    inline = raw.get("scenario")
    if isinstance(inline, Mapping):
        return inline
    scenario_id = raw.get("scenario_id")
    keys = [str(scenario_id)] if scenario_id else []
    keys.extend((candidate.merchant_id, candidate.merchant, candidate.platform))
    for key in keys:
        if key in scenario_map:
            return scenario_map[key]
        folded = key.casefold()
        for available, scenario in scenario_map.items():
            if available.casefold() == folded:
                return scenario
    return {}


def _expand_additional_spend(
    basket: Mapping[str, Any],
    grouped: dict[str, list[Mapping[str, Any]]],
    scenario_map: Mapping[str, Mapping[str, Any]],
    *,
    allowed_match_statuses: frozenset[str],
    include_unavailable: bool,
) -> tuple[Mapping[str, Any], dict[str, str], list[dict[str, Any]]]:
    """Make fixed purchases participate in the same order search and quotes.

    These are customer estimates, not catalog offers. Each positive shop
    subtotal is a single mandatory requirement with quantity one. When the
    supplied offers cover multiple locations, one candidate per order group
    lets the planner choose where to buy that subtotal without merging stores
    or counting the amount twice. Its merchandise participates in every fee
    boundary and lower bound, even when the shop supplies no catalog items.
    """

    amounts = normalize_additional_spend(basket.get("additional_spend"))
    if not amounts:
        return basket, amounts, []
    items = _basket_item_rows(basket)
    requested_ids = {item.canonical_id for item in _items({"items": items})} if items else set()
    audit: list[dict[str, Any]] = []
    for shop, amount in amounts.items():
        metadata = {
            "label": shop, "merchant": shop, "merchant_id": shop,
            "platform": "unknown", "order_group": shop, "scenario_id": shop,
        }
        matching: list[_Candidate] = []
        for canonical_id, rows in grouped.items():
            if canonical_id not in requested_ids:
                continue
            shop_rows = [
                raw for raw in rows
                if _slug(raw.get("merchant_id") or raw.get("merchant") or raw.get("store")) == shop
            ]
            if shop_rows:
                prepared, _warnings = _prepare_candidates(
                    canonical_id, shop_rows,
                    allowed_match_statuses=allowed_match_statuses,
                    include_unavailable=include_unavailable,
                )
                matching.extend(prepared)
        matching_by_group: dict[str, list[_Candidate]] = {}
        for candidate in matching:
            matching_by_group.setdefault(candidate.order_group, []).append(candidate)
        canonical_id = f"__additional_spend__:{shop}"
        if canonical_id in grouped:
            raise ValueError(f"reserved additional-spend canonical_id: {canonical_id}")
        description = f"{metadata['label']} additional subtotal"
        base_row: dict[str, Any] = {
            **metadata,
            "canonical_id": canonical_id,
            "offer_id": f"additional_spend:{shop}",
            "description": description,
            "unit_price": amount,
            "tax_code": "grocery",
            "is_additional_spend": True,
            "additional_spend_shop": shop,
            "additional_spend_amount": amount,
            "additional_spend_label": description,
        }
        location_rows = []
        # Each checkout scope keeps its own fee scenario. The caller specifies
        # a retailer subtotal, so choosing among its locations is part of the
        # search, just like choosing a location for a catalog requirement.
        for order_group in sorted(matching_by_group) or [metadata["order_group"]]:
            row = dict(base_row)
            group_candidates = matching_by_group.get(order_group, [])
            if group_candidates:
                representative = group_candidates[0]
                scenario = _scenario_for(representative, scenario_map)
                if any(_scenario_for(candidate, scenario_map) != scenario for candidate in group_candidates):
                    raise ValueError(f"additional_spend.{shop} has conflicting shop scenarios")
                row.update(
                    merchant_id=representative.merchant_id,
                    merchant=representative.merchant,
                    platform=representative.platform,
                    order_group=representative.order_group,
                    scenario=scenario,
                )
                if representative.raw.get("scenario_id"):
                    row["scenario_id"] = representative.raw["scenario_id"]
                for field in ("store_id", "location_id", "location_name"):
                    if representative.raw.get(field) is not None:
                        row[field] = representative.raw[field]
            location_rows.append(row)
            audit.append({
                "shop": shop,
                "label": description,
                "amount": amount,
                "merchant_id": row["merchant_id"],
                "order_group": row["order_group"],
                "scenario_id": _scenario_for(
                    _Candidate(
                        canonical_id, row["merchant_id"], row["merchant"], row["platform"],
                        row, Decimal(amount), row["offer_id"], row["order_group"],
                    ),
                    scenario_map,
                ).get("id"),
                "source": "customer_entered",
                "tax_code": "grocery",
                "is_catalog_product": False,
            })
        grouped[canonical_id] = location_rows
        items.append({
            "canonical_id": canonical_id,
            "quantity": 1,
            "description": description,
            "source": "customer_entered",
        })
    return {**basket, "items": items}, amounts, audit


def _additional_spend_assignment_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
    if raw.get("is_additional_spend") is not True:
        return {}
    return {
        "is_additional_spend": True,
        "additional_spend_shop": raw["additional_spend_shop"],
        "additional_spend_amount": raw["additional_spend_amount"],
        "additional_spend_label": raw["additional_spend_label"],
        "source": "customer_entered",
        "quantity_source": "customer_entered_subtotal",
        "is_catalog_product": False,
    }


def _additional_spend_result_fields(
    amounts: Mapping[str, str], audit: Sequence[Mapping[str, Any]],
    assignments: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    if not amounts:
        return {}
    selected_locations = {
        (row["additional_spend_shop"], row["order_group"])
        for row in assignments if row.get("is_additional_spend") is True
    }
    return {
        "additional_spend": dict(amounts),
        "additional_spend_total": f"{sum((Decimal(value) for value in amounts.values()), Decimal('0')):.2f}",
        "additional_spend_audit": [
            dict(row) for row in audit
            if (row["shop"], row["order_group"]) in selected_locations
        ],
    }


def _additional_spend_location_warnings(audit: Sequence[Mapping[str, Any]]) -> list[str]:
    locations: dict[str, set[str]] = {}
    for row in audit:
        locations.setdefault(str(row["shop"]), set()).add(str(row["order_group"]))
    return [
        f"{shop} includes additional purchases once. Check the selected store subtotal."
        for shop, groups in locations.items() if len(groups) > 1
    ]


def _package_value_bounds(raw: Mapping[str, Any]) -> tuple[Decimal, Decimal, str] | None:
    """Return guaranteed minimum/maximum content per purchased package.

    ``package_measure_semantics`` decides whether ``package_value`` is a total
    net amount or a per-component amount. ``package_quantity`` is descriptive
    contained-piece evidence and is never multiplied into mass or volume
    coverage; count demands handle that independent evidence separately.
    Invalid or missing evidence returns ``None`` so callers can expose
    uncertainty instead of inventing coverage.
    """

    package_unit = str(raw.get("package_unit") or "").strip()
    if not package_unit:
        return None
    package_value = raw.get("package_value")
    values: list[Decimal] = []
    if isinstance(package_value, (int, float, Decimal)) and not isinstance(package_value, bool):
        try:
            value = parse_decimal(package_value)
        except (InvalidOperation, ValueError):
            return None
        if value <= 0:
            return None
        values = [value]
    elif isinstance(package_value, (list, tuple)) and package_value:
        for value in package_value:
            if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
                return None
            try:
                parsed = parse_decimal(value)
            except (InvalidOperation, ValueError):
                return None
            if parsed <= 0:
                return None
            values.append(parsed)
    if not values:
        return None
    measure_semantics = str(raw.get("package_measure_semantics") or "").strip()
    if measure_semantics == "conflict":
        return None
    raw_multiplier = raw.get("package_multiplier", 1)
    if raw_multiplier in (None, ""):
        multiplier = Decimal("1")
    else:
        try:
            multiplier = parse_decimal(raw_multiplier)
        except (InvalidOperation, ValueError):
            return None
        if multiplier <= 0:
            return None
    if measure_semantics in {"total_net", "ambiguous_minimum", "conflict"}:
        multiplier = Decimal("1")
    # ``package_quantity`` describes the number of pieces.
    # Only an explicit ``package_multiplier`` (for example ``2 x 1 lb``)
    # changes the guaranteed content of one checkout package.
    return min(values) * multiplier, max(values) * multiplier, package_unit


def _explicit_contained_piece_count(raw: Mapping[str, Any]) -> Decimal | None:
    """Return independently stated multipack piece count when usable.

    Parsers use ``1`` as the neutral package count for ordinary measured
    products, so only a value above one proves that a checkout package contains
    multiple recipe-countable pieces.  This evidence is independent of whether
    a multipack's stated mass is total-net or per-component.
    """

    if raw.get("package_measure_semantics") == "conflict":
        return None
    value = raw.get("package_quantity")
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        count = parse_decimal(value)
    except (InvalidOperation, ValueError):
        return None
    if (
        not count.is_finite()
        or count <= 1
        or count != count.to_integral_value()
    ):
        return None
    return count


def _count_coverage_bounds(
    raw: Mapping[str, Any],
    demand_unit: Any,
) -> tuple[Decimal, Decimal, str] | None:
    """Project explicit contained pieces only onto an each/count demand."""

    normalized_demand_unit = canonical_unit(str(demand_unit or "").strip())
    if COUNT_UNITS.get(normalized_demand_unit or "") != "each":
        return None
    count = _explicit_contained_piece_count(raw)
    if count is None:
        return None
    return count, count, "ct"


def _package_evidence_declared(raw: Mapping[str, Any]) -> bool:
    package_value = raw.get("package_value")
    package_unit = str(raw.get("package_unit") or "").strip()
    return package_value not in (None, "") or bool(package_unit)


def _assignment_package_fields(
    raw: Mapping[str, Any],
    quantity: Decimal,
    *,
    demand_quantity: Any = None,
    demand_unit: Any = None,
    suppress_coverage: bool = False,
) -> dict[str, Any]:
    package_value = raw.get("package_value")
    package_unit = str(raw.get("package_unit", "") or "")
    fields: dict[str, Any] = {
        "offer_key": raw.get("offer_key"),
        # ``unit_price`` is the package charge used for quotation.  Keep the
        # displayed source-card basis beside it when catalog evidence supplies
        # one.
        "package_price": raw.get("package_price", raw.get("unit_price")),
        "estimated_total_price": raw.get("estimated_total_price"),
        "price_semantics": raw.get("price_semantics"),
        "package_value_semantics": raw.get("package_value_semantics"),
        "listed_unit_price": raw.get("listed_unit_price"),
        "listed_unit": raw.get("listed_unit"),
        "package_value": package_value,
        "package_unit": package_unit or None,
        "raw_package_value": raw.get("raw_package_value"),
        "raw_package_unit": raw.get("raw_package_unit"),
        "package_quantity": raw.get("package_quantity"),
        "package_multiplier": raw.get("package_multiplier"),
        "package_measure_semantics": raw.get("package_measure_semantics"),
        "package_measure_warnings": list(raw.get("package_measure_warnings", ()) or ()),
        "package_unit_review": raw.get("package_unit_review"),
        "package_unit_review_note": raw.get("package_unit_review_note"),
        "checkout_unit": raw.get("checkout_unit"),
        "package_count": str(quantity),
    }
    bounds = _package_value_bounds(raw)
    count_bounds = _count_coverage_bounds(raw, demand_unit)
    if count_bounds is not None and (
        bounds is None
        or convert_quantity(Decimal("1"), str(demand_unit), bounds[2]) is None
    ):
        # For a count demand, ``2 ct`` is coverage evidence while the adjacent
        # ``6 oz`` remains package metadata.  Do not present mass as though it
        # proved how many requested pieces are covered.
        bounds = count_bounds
    if bounds is not None and not suppress_coverage:
        minimum_value, maximum_value, package_unit = bounds
        minimum_covered = minimum_value * quantity
        estimated_catch_weight = raw.get("package_value_semantics") == "estimated_catch_weight"
        covered_prefix = "estimated_covered" if estimated_catch_weight else "covered"
        fields[f"{covered_prefix}_quantity"] = format(minimum_covered.normalize(), "f")
        fields[f"{covered_prefix}_unit"] = package_unit
        if maximum_value is not None and maximum_value != minimum_value:
            maximum_covered = maximum_value * quantity
            minimum_text = format(minimum_covered.normalize(), "f")
            maximum_text = format(maximum_covered.normalize(), "f")
            fields[f"{covered_prefix}_quantity_min"] = minimum_text
            fields[f"{covered_prefix}_quantity_max"] = maximum_text
            fields[f"{covered_prefix}_quantity_range"] = f"{minimum_text}-{maximum_text}"
        if demand_quantity not in (None, "") and demand_unit:
            normalized_demand = convert_quantity(
                demand_quantity,
                str(demand_unit),
                package_unit,
            )
            if normalized_demand is not None:
                normalized_demand = normalized_demand.quantize(Decimal("0.0001"))
                comparison_quantity = minimum_covered
                delta = (comparison_quantity - normalized_demand).quantize(Decimal("0.0001"))
                fields["demand_quantity_normalized"] = format(normalized_demand.normalize(), "f")
                if delta >= 0:
                    prefix = "estimated_leftover" if estimated_catch_weight else "leftover"
                    fields[f"{prefix}_quantity"] = format(delta.normalize(), "f")
                    fields[f"{prefix}_unit"] = package_unit
                else:
                    prefix = "estimated_coverage_gap" if estimated_catch_weight else "coverage_gap"
                    fields[prefix] = format((-delta).normalize(), "f")
                    fields[f"{prefix}_unit"] = package_unit
    return fields


def _finalize_purchase_quantity(
    quantity: Decimal,
    quantity_source: str,
    raw: Mapping[str, Any],
    *,
    package_count: bool = False,
) -> tuple[Decimal, str]:
    """Round indivisible checkout/package counts before any price arithmetic."""

    checkout_unit_text = str(raw.get("checkout_unit") or "").strip()
    checkout_unit = canonical_unit(checkout_unit_text) if checkout_unit_text else None
    allows_fraction = checkout_unit in MASS_TO_G or checkout_unit in VOLUME_TO_ML
    # An unknown or absent unit cannot prove that the retailer accepts partial
    # quantities, so treat it as one ordinary listing conservatively.
    is_discrete = package_count or checkout_unit in COUNT_UNITS or not allows_fraction
    if not is_discrete or quantity <= 0:
        return quantity, quantity_source
    rounded = quantity.to_integral_value(rounding=ROUND_CEILING)
    if rounded != quantity:
        if not quantity_source.endswith(_DISCRETE_ROUND_UP_SUFFIX):
            quantity_source = f"{quantity_source}{_DISCRETE_ROUND_UP_SUFFIX}"
        return rounded, quantity_source
    return quantity, quantity_source


def _quantity_source_base(quantity_source: str) -> str:
    base = quantity_source
    while True:
        for suffix in (_DISCRETE_ROUND_UP_SUFFIX, _CANDIDATE_MINIMUM_SUFFIX):
            if base.endswith(suffix):
                base = base[:-len(suffix)]
                break
        else:
            return base


def _is_single_dimension_recipe_need(item: _Item) -> bool:
    """Whether ranking must be backed by same-dimension package evidence."""

    quantity_semantics = str(item.overrides.get("quantity_semantics") or "").casefold()
    quantity_basis = str(item.overrides.get("quantity_basis") or "").casefold()
    # Current recipe clients send both markers.  Older clients sent only the
    # explicit recipe-demand basis; accepting that narrow legacy shape keeps an
    # unverifiable count package from outranking a same-dimension package.
    if quantity_semantics != "recipe_need" and quantity_basis != "recipe_demand":
        return False
    if quantity_basis == "mixed_demand":
        return False
    demand_value = item.overrides.get("demand_quantity")
    demand_unit_text = str(item.overrides.get("demand_unit") or "").strip()
    if demand_value in (None, "") or not demand_unit_text:
        return False
    try:
        demand = parse_decimal(demand_value)
    except ValueError:
        return False
    demand_unit = canonical_unit(demand_unit_text)
    if (
        not demand.is_finite()
        or demand <= 0
        or demand_unit not in {*MASS_TO_G, *VOLUME_TO_ML, *COUNT_UNITS}
    ):
        return False

    # Some callers retain the underlying recipe rows after aggregating them.
    # Only guard a scalar summary when every retained row is convertible to the
    # declared demand unit; mixed user/recipe dimensions keep their existing
    # conservative behavior.
    details = item.overrides.get("demands")
    if isinstance(details, (list, tuple)):
        for detail in details:
            if not isinstance(detail, Mapping):
                return False
            detail_value = detail.get("quantity")
            detail_unit = str(detail.get("unit") or "").strip()
            if detail_value in (None, "") or not detail_unit:
                return False
            try:
                converted = convert_quantity(detail_value, detail_unit, demand_unit_text)
            except ValueError:
                return False
            if converted is None or not converted.is_finite() or converted <= 0:
                return False
    return True


def _is_unquotable_dimension_source(item: _Item, quantity_source: str) -> bool:
    return (
        _is_single_dimension_recipe_need(item)
        and _quantity_source_base(quantity_source) in {
            "unknown_package_default_one",
            "mixed_demand_conservative",
        }
    )


def _dimensionally_eligible_candidates(
    item: _Item,
    candidates: Sequence[_Candidate],
    quantity_sources: Sequence[str],
) -> tuple[list[_Candidate], frozenset[int]]:
    """Exclude unprovable fallbacks only when a quotable alternative exists."""

    if len(candidates) != len(quantity_sources):
        raise RuntimeError("planner candidate quantity-state mismatch")
    unquotable = {
        id(candidate)
        for candidate, source in zip(candidates, quantity_sources)
        if _is_unquotable_dimension_source(item, source)
    }
    if not unquotable or len(unquotable) == len(candidates):
        return list(candidates), frozenset()
    return (
        [candidate for candidate in candidates if id(candidate) not in unquotable],
        frozenset(unquotable),
    )


def _candidate_purchase_quantity(item: _Item, raw: Mapping[str, Any]) -> Decimal | None:
    explicit = raw.get("purchase_quantity")
    if explicit in (None, ""):
        return None
    try:
        quantity = parse_decimal(explicit)
    except ValueError:
        raise ValueError(
            f"candidate {item.canonical_id} has invalid purchase_quantity: {explicit!r}"
        ) from None
    if quantity <= 0:
        raise ValueError(
            f"candidate {item.canonical_id} has invalid purchase_quantity: {explicit!r}"
        )
    return quantity


def _purchase_quantity_floor(item: _Item) -> Decimal:
    raw_floor = item.overrides.get("purchase_quantity_floor", 0)
    if raw_floor in (None, ""):
        return Decimal("0")
    try:
        floor = parse_decimal(raw_floor)
    except ValueError:
        raise ValueError(
            f"basket item {item.canonical_id} has invalid purchase_quantity_floor: {raw_floor!r}"
        ) from None
    if floor < 0:
        raise ValueError(
            f"basket item {item.canonical_id} has invalid purchase_quantity_floor: {raw_floor!r}"
        )
    return floor


def _uses_container_proxy_package_count(
    item: _Item,
    raw: Mapping[str, Any],
    bounds: tuple[Decimal, Decimal, str] | None,
) -> bool:
    """Whether a legacy recipe container count should become package count."""

    if str(item.overrides.get("quantity_semantics") or "").casefold() != "container_proxy":
        return False
    demand_unit_text = str(item.overrides.get("demand_unit") or "").strip()
    if demand_unit_text in _CONTAINER_PROXY_EXCLUDED_UNITS:
        return False
    demand_unit = canonical_unit(demand_unit_text)
    if demand_unit is None or COUNT_UNITS.get(demand_unit) != "pack":
        return False

    if bounds is not None:
        _package_min, _package_max, package_unit = bounds
        demand = parse_decimal(item.overrides.get("demand_quantity"))
        converted = convert_quantity(demand, demand_unit_text, package_unit)
        if converted is not None and converted > 0:
            # A verifiable count package (for example 2 bottles per pack) has
            # stronger evidence and stays on the normal package conversion.
            return False

    checkout_unit_text = str(raw.get("checkout_unit") or "").strip()
    checkout_unit = canonical_unit(checkout_unit_text) if checkout_unit_text else None
    return not (
        bounds is None
        and (checkout_unit in MASS_TO_G or checkout_unit in VOLUME_TO_ML)
    )


def _add_purchase_floor(
    quantity: Decimal,
    quantity_source: str,
    purchase_floor: Decimal,
    raw: Mapping[str, Any],
) -> tuple[Decimal, str]:
    if purchase_floor <= 0:
        return quantity, quantity_source
    floor_quantity, floor_source = _finalize_purchase_quantity(
        purchase_floor, "mixed_demand_floor", raw, package_count=True,
    )
    mixed_source = "mixed_demand_floor"
    if (
        quantity_source.endswith(_DISCRETE_ROUND_UP_SUFFIX)
        or floor_source.endswith(_DISCRETE_ROUND_UP_SUFFIX)
    ):
        mixed_source = f"{mixed_source}{_DISCRETE_ROUND_UP_SUFFIX}"
    combined = quantity + floor_quantity
    if combined == combined.to_integral_value():
        combined = combined.to_integral_value()
    return combined, mixed_source


def _apply_candidate_purchase_minimum(
    quantity: Decimal,
    quantity_source: str,
    candidate_minimum: Decimal | None,
    raw: Mapping[str, Any],
    *,
    package_count: bool = False,
) -> tuple[Decimal, str]:
    if candidate_minimum is None:
        return quantity, quantity_source
    minimum, minimum_source = _finalize_purchase_quantity(
        candidate_minimum,
        "explicit_purchase_quantity",
        raw,
        package_count=package_count,
    )
    if minimum > quantity:
        source = f"{quantity_source}{_CANDIDATE_MINIMUM_SUFFIX}"
        if (
            minimum_source.endswith(_DISCRETE_ROUND_UP_SUFFIX)
            and not quantity_source.endswith(_DISCRETE_ROUND_UP_SUFFIX)
        ):
            source = f"{source}{_DISCRETE_ROUND_UP_SUFFIX}"
        return minimum, source
    return quantity, quantity_source


def _effective_purchase_quantity(item: _Item, raw: Mapping[str, Any]) -> tuple[Decimal, str]:
    """Resolve a line's purchase count without confusing recipe demand with packs.

    Manual carts historically use ``item.quantity`` as a checkout-line count.
    Recipe review rows may additionally carry ``demand_quantity`` and
    ``demand_unit``; for those rows a candidate's package evidence determines
    how many packages are needed.  The minimum stated package size is used for
    variable-weight ranges, so the result never claims coverage that the offer
    does not guarantee.  Missing package evidence is deliberately conservative:
    one listing is selected and the demand remains visible in the assignment.
    """

    demand_value = item.overrides.get("demand_quantity")
    demand_unit = str(item.overrides.get("demand_unit") or "").strip()
    purchase_floor = _purchase_quantity_floor(item)
    candidate_minimum = _candidate_purchase_quantity(item, raw)
    if str(item.overrides.get("quantity_basis") or "") == "explicit_purchase_floor_after_inventory":
        quantity, source = _finalize_purchase_quantity(
            parse_decimal(item.quantity),
            "explicit_purchase_floor_after_inventory",
            raw,
            package_count=True,
        )
        return _apply_candidate_purchase_minimum(
            quantity,
            source,
            candidate_minimum,
            raw,
            package_count=_package_value_bounds(raw) is not None,
        )
    if demand_value in (None, "") or not demand_unit:
        if str(item.overrides.get("quantity_basis") or "") == "mixed_demand":
            # Mixed dimensions (for example 2 lb + 1 each) cannot be honestly
            # collapsed into the legacy checkout count.  One listing is the
            # least misleading default; the assignment warning asks the
            # shopper to verify coverage rather than silently buying N packs.
            # A resolved cart may carry an explicit bare-package floor in
            # addition to mixed demand (e.g. ``2 lb`` plus one manually added
            # package). Preserve that floor; legacy hand-authored mixed rows
            # without it retain the one-listing fallback.
            quantity, source = _finalize_purchase_quantity(
                Decimal("1"), "mixed_demand_conservative", raw, package_count=True,
            )
            quantity, source = _add_purchase_floor(
                quantity, source, purchase_floor, raw,
            )
            return _apply_candidate_purchase_minimum(
                quantity,
                source,
                candidate_minimum,
                raw,
                package_count=_package_value_bounds(raw) is not None,
            )
        quantity, source = _finalize_purchase_quantity(
            parse_decimal(item.quantity), "line_quantity", raw, package_count=True,
        )
        quantity, source = _add_purchase_floor(
            quantity, source, purchase_floor, raw,
        )
        return _apply_candidate_purchase_minimum(
            quantity,
            source,
            candidate_minimum,
            raw,
            package_count=_package_value_bounds(raw) is not None,
        )
    demand = parse_decimal(demand_value)
    if not demand.is_finite() or demand <= 0:
        raise ValueError(f"basket item {item.canonical_id} has invalid demand_quantity")

    bounds = _package_value_bounds(raw)
    if bounds is not None:
        package_min, _package_max, package_unit = bounds
        demand_in_package_unit = convert_quantity(demand, demand_unit, package_unit)
        if demand_in_package_unit is not None and demand_in_package_unit > 0:
            packages = (demand_in_package_unit / package_min).to_integral_value(rounding=ROUND_CEILING)
            if purchase_floor > 0:
                # A bare numeric row is an explicit additional package
                # request, not an alternative spelling of the cooking demand.
                # Add it after demand-based rounding so it cannot be silently
                # swallowed by ``max``.
                quantity, source = _add_purchase_floor(
                    packages, "package_round_up", purchase_floor, raw,
                )
                return _apply_candidate_purchase_minimum(
                    quantity, source, candidate_minimum, raw, package_count=True,
                )
            if raw.get("package_value_semantics") == "estimated_catch_weight":
                quantity, source = _finalize_purchase_quantity(
                    packages, "estimated_package_round_up", raw, package_count=True,
                )
            else:
                quantity, source = _finalize_purchase_quantity(
                    packages, "package_round_up", raw, package_count=True,
                )
            return _apply_candidate_purchase_minimum(
                quantity, source, candidate_minimum, raw, package_count=True,
            )

    contained_count = _explicit_contained_piece_count(raw)
    normalized_demand_unit = canonical_unit(demand_unit)
    if (
        contained_count is not None
        and COUNT_UNITS.get(normalized_demand_unit or "") == "each"
    ):
        packages = (demand / contained_count).to_integral_value(rounding=ROUND_CEILING)
        if purchase_floor > 0:
            quantity, source = _add_purchase_floor(
                packages, "contained_count_round_up", purchase_floor, raw,
            )
        else:
            quantity, source = _finalize_purchase_quantity(
                packages, "contained_count_round_up", raw, package_count=True,
            )
        return _apply_candidate_purchase_minimum(
            quantity, source, candidate_minimum, raw, package_count=True,
        )

    if _uses_container_proxy_package_count(item, raw, bounds):
        packages = demand.to_integral_value(rounding=ROUND_CEILING)
        quantity, source = _finalize_purchase_quantity(
            packages, "container_proxy_package_count", raw, package_count=True,
        )
        quantity, source = _add_purchase_floor(
            quantity, source, purchase_floor, raw,
        )
        return _apply_candidate_purchase_minimum(
            quantity, source, candidate_minimum, raw, package_count=True,
        )

    # A weighted checkout line (for example, sold-by-the-pound) has no fixed
    # package to round.  Preserve the requested quantity in that unit.
    checkout_unit = str(raw.get("checkout_unit") or "").strip()
    if checkout_unit and (bounds is not None or not _package_evidence_declared(raw)):
        checkout_quantity = convert_quantity(demand, demand_unit, checkout_unit)
        if checkout_quantity is not None and checkout_quantity > 0:
            checkout_quantity, checkout_source = _finalize_purchase_quantity(
                checkout_quantity, "weighted_checkout_quantity", raw,
            )
            checkout_quantity, checkout_source = _add_purchase_floor(
                checkout_quantity, checkout_source, purchase_floor, raw,
            )
            return _apply_candidate_purchase_minimum(
                checkout_quantity,
                checkout_source,
                candidate_minimum,
                raw,
                package_count=_package_value_bounds(raw) is not None,
            )

    # Unknown package size must not turn a 4 lb cooking demand into four bags.
    # Keep one listing and expose the unrounded demand to the review surface;
    # an explicit bare-package floor is still an additional minimum.
    if purchase_floor > 0:
        quantity, source = _add_purchase_floor(
            Decimal("1"), "unknown_package_default_one", purchase_floor, raw,
        )
    else:
        quantity, source = Decimal("1"), "unknown_package_default_one"
    return _apply_candidate_purchase_minimum(
        quantity,
        source,
        candidate_minimum,
        raw,
        package_count=_package_value_bounds(raw) is not None,
    )


def _suppress_assignment_coverage(
    item: _Item,
    raw: Mapping[str, Any],
    quantity_source: str,
) -> bool:
    return (
        _uses_container_proxy_package_count(item, raw, _package_value_bounds(raw))
        or _is_unquotable_dimension_source(item, quantity_source)
    )


def _quantity_warning_messages(
    item: _Item,
    quantity_source: str,
    price_semantics: Any,
    package_measure_semantics: Any = None,
    package_unit_review: Any = None,
) -> list[str]:
    """Return audit warnings for one selected item/candidate assignment."""

    base_source = _quantity_source_base(quantity_source)
    candidate_minimum_applied = _CANDIDATE_MINIMUM_SUFFIX in quantity_source
    warnings: list[str] = []
    if base_source in {
        "unknown_package_default_one", "mixed_demand_conservative",
        "mixed_demand_floor", "estimated_package_round_up",
    }:
        reason = (
            "Unknown package size"
            if base_source == "unknown_package_default_one"
            else "Extra packages added after unit conversion"
            if base_source == "mixed_demand_floor"
            else "Quantity is based on estimated weight. Actual charges may vary"
            if base_source == "estimated_package_round_up"
            else "Cannot fully convert requested units to packages"
        )
        suffix = (
            ". Priced at the minimum quantity. Verify coverage."
            if candidate_minimum_applied
            and base_source in {"unknown_package_default_one", "mixed_demand_conservative"}
            else
            ". Priced for one item. Verify coverage."
            if base_source in {"unknown_package_default_one", "mixed_demand_conservative"}
            else ". Verify coverage."
        )
        warnings.append(f"{_item_warning_label(item)} - {reason}{suffix}")
    if price_semantics == "estimated_catch_weight_total":
        warnings.append(
            f"{_item_warning_label(item)} - Estimated total. Actual weights and charges may vary."
        )
    if package_measure_semantics == "ambiguous_minimum":
        if base_source == "contained_count_round_up":
            warnings.append(
                f"{_item_warning_label(item)} - Quantity is based on the listed item count. "
                "Verify total package weight."
            )
        else:
            warnings.append(
                f"{_item_warning_label(item)} - Cannot verify the total size of this multipack. "
                "Verify the assumed minimum of one labeled unit per pack."
            )
    if isinstance(package_unit_review, Mapping):
        note = str(package_unit_review.get("note") or "").strip()
        source_ref = str(package_unit_review.get("source_ref") or "").strip()
        if note:
            evidence = f" (source {source_ref})" if source_ref else ""
            warnings.append(f"{_item_warning_label(item)} - {note}{evidence}")
    return warnings


def _quantity_uncertainty(
    quantity_source: str,
    price_semantics: Any,
    package_measure_semantics: Any = None,
) -> str | None:
    base_source = _quantity_source_base(quantity_source)
    candidate_minimum_applied = _CANDIDATE_MINIMUM_SUFFIX in quantity_source
    if price_semantics == "estimated_catch_weight_total":
        return "Weight and price are estimates. Confirm the final amount at checkout."
    if package_measure_semantics == "ambiguous_minimum":
        if base_source == "contained_count_round_up":
            return "Quantity is based on the listed item count. Verify total weight."
        return "Ambiguous multipack size. Verify the assumed minimum of one labeled unit per pack."
    if base_source == "mixed_demand_floor":
        return "Extra packages added after unit conversion. Verify coverage."
    if base_source == "estimated_package_round_up":
        return "Weight and price are estimates. Confirm the final amount at checkout."
    if candidate_minimum_applied and base_source == "unknown_package_default_one":
        return "Unknown package size. Priced at the minimum quantity. Verify coverage."
    if candidate_minimum_applied and base_source == "mixed_demand_conservative":
        return "Cannot fully convert requested units to packages. Priced at the minimum quantity. Verify coverage."
    if base_source in {"unknown_package_default_one", "mixed_demand_conservative"}:
        return "Package size is missing or units are mixed. Check the assumed single item quantity."
    return None


def plan_basket(
    basket: Mapping[str, Any],
    candidates: Mapping[str, Any] | Iterable[Mapping[str, Any]],
    scenarios: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None = None,
    *,
    on: Any = None,
    max_plans: int = 200,
    max_combinations: int = 2000,
    allowed_match_statuses: Iterable[str] = _DEFAULT_MATCH_STATUSES,
    include_unavailable: bool = False,
) -> list[dict[str, Any]]:
    """Return ranked whole-order and split-order plans for a requested basket.

    ``basket`` accepts ``items`` (or ``lines``) containing one
    ``canonical_id`` and positive ``quantity`` per item.  A recipe-aware item
    may additionally carry ``demand_quantity``/``demand_unit``; those fields
    describe cooking need and are converted to candidate package counts before
    the quote is calculated.  ``candidates`` is
    either a mapping of canonical ID to explicit candidate rows or a flat list
    of rows.  Candidate rows must name a merchant/platform and an explicit
    ``unit_price`` (``current_price`` is accepted for an exported offer).  A
    row's ``match_status`` may be ``confirmed`` or ``candidate`` by default;
    ``manual_review`` and ``rejected`` never enter a plan.

    Each Cartesian assignment is grouped by ``order_group`` (defaulting to
    merchant) into one order.  The resulting orders are passed through
    :func:`compare_plans`, so thresholds, taxes, membership and cashback are
    calculated exactly as they are for hand-authored plans.

    Optional ``basket.additional_spend`` maps merchant IDs
    to fixed product subtotals for purchases outside the supplied catalog.
    These mandatory grocery purchases join the shop's order and participate
    in all normal quote rules; they also support a basket with no catalog items.
    """
    if max_plans < 1 or max_combinations < 1:
        raise ValueError("max_plans and max_combinations must be positive")
    grouped = _candidate_rows(candidates)
    allowed = frozenset(str(value).casefold() for value in allowed_match_statuses)
    scenario_map = _scenario_map(scenarios)
    basket, additional_spend, additional_spend_audit = _expand_additional_spend(
        basket, grouped, scenario_map,
        allowed_match_statuses=allowed,
        include_unavailable=include_unavailable,
    )
    item_list = _items(basket)
    warning_set = _additional_spend_location_warnings(additional_spend_audit)
    promotion_not_modeled = False
    options: list[list[tuple[_Item, _Candidate]]] = []
    for item in item_list:
        rows = grouped.get(item.canonical_id, [])
        prepared, warnings = _prepare_candidates(
            item.canonical_id,
            rows,
            allowed_match_statuses=allowed,
            include_unavailable=include_unavailable,
        )
        warning_set.extend(warnings)
        if not prepared:
            raise ValueError(f"no usable explicit candidates for {item.canonical_id}")
        quantity_sources = [
            _effective_purchase_quantity(item, candidate.raw)[1]
            for candidate in prepared
        ]
        prepared, _excluded = _dimensionally_eligible_candidates(
            item, prepared, quantity_sources,
        )
        if any(
            _promotion_model_status(candidate.raw) == _PROMOTION_NOT_MODELED_STATUS
            for candidate in prepared
        ):
            promotion_not_modeled = True
        options.append([(item, candidate) for candidate in prepared])

    combination_count = 1
    for values in options:
        combination_count *= len(values)
    truncated = combination_count > max_combinations
    assignments_iter = islice(product(*options), max_combinations)
    raw_plans: list[dict[str, Any]] = []
    for ordinal, assignment in enumerate(assignments_iter, 1):
        order_groups: dict[str, list[dict[str, Any]]] = {}
        assignment_rows: list[dict[str, Any]] = []
        plan_warnings: list[str] = []
        for item, candidate in assignment:
            raw = candidate.raw
            price_text = f"{candidate.unit_price.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"
            effective_quantity, quantity_source = _effective_purchase_quantity(item, raw)
            plan_warnings.extend(
                _quantity_warning_messages(
                    item,
                    quantity_source,
                    raw.get("price_semantics"),
                    raw.get("package_measure_semantics"),
                    raw.get("package_unit_review"),
                )
            )
            candidate_description = next(
                (
                    str(raw.get(field)).strip()
                    for field in ("description", "name", "source_title", "title")
                    if raw.get(field) not in (None, "") and str(raw.get(field)).strip()
                ),
                item.description or item.canonical_id,
            )
            line: dict[str, Any] = {
                "id": str(raw.get("offer_id", raw.get("id", candidate.offer_id))),
                "canonical_id": item.canonical_id,
                # Use the selected candidate's own label when auto mode widens
                # the family; the source title remains available below as
                # immutable checkout evidence.
                "description": candidate_description,
                "unit_price": price_text,
                "quantity": effective_quantity,
                "tax_code": raw.get("tax_code", item.overrides.get("tax_code", "grocery")),
            }
            if "discounts" in item.overrides:
                line["discounts"] = item.overrides["discounts"]
            elif "discounts" in raw:
                line["discounts"] = raw["discounts"]
            order_groups.setdefault(candidate.order_group, []).append(line)
            assignment_rows.append({
                "canonical_id": item.canonical_id,
                "quantity": str(effective_quantity),
                "quantity_source": quantity_source,
                "quantity_uncertainty": _quantity_uncertainty(
                    quantity_source,
                    raw.get("price_semantics"),
                    raw.get("package_measure_semantics"),
                ),
                "demand_quantity": item.overrides.get("demand_quantity"),
                "demand_unit": item.overrides.get("demand_unit"),
                "quantity_basis": item.overrides.get("quantity_basis"),
                "quantity_confidence": item.overrides.get("quantity_confidence"),
                "quantity_semantics": item.overrides.get("quantity_semantics"),
                "quantity_model": item.overrides.get("quantity_model"),
                "source": item.overrides.get("source"),
                "confidence": item.overrides.get("confidence"),
                "yield_factor": item.overrides.get("yield_factor"),
                "servings": item.overrides.get("servings"),
                "edible_fraction": item.overrides.get("edible_fraction"),
                "waste": item.overrides.get("waste"),
                "requested_quantity": item.overrides.get("requested_quantity"),
                "requested_unit": item.overrides.get("requested_unit"),
                "purchase_quantity_floor": item.overrides.get("purchase_quantity_floor"),
                "requirement_key": item.overrides.get("requirement_key"),
                "requested_name": item.overrides.get("requested_name"),
                "recipe_uses": list(item.overrides.get("recipe_uses", ()) or ()),
                "demands": list(item.overrides.get("demands", ()) or ()),
                "source_id": raw.get("source_id"),
                "merchant_id": candidate.merchant_id,
                "merchant": candidate.merchant,
                "platform": candidate.platform,
                "order_group": candidate.order_group,
                "offer_id": candidate.offer_id,
                "unit_price": price_text,
                "description": line["description"],
                "match_status": raw.get("match_status", raw.get("status")),
                "source_ref": raw.get("source_ref"),
                "source_title": raw.get("source_title", raw.get("title")),
                "external_id": raw.get("external_id"),
                "sku": raw.get("sku"),
                "source_url": raw.get("source_url"),
                "store_id": raw.get("store_id"),
                "location_id": raw.get("location_id"),
                "location_name": raw.get("location_name"),
                "fetched_at": raw.get("fetched_at"),
                "freshness_status": raw.get("freshness_status"),
                "freshness_observed_at": raw.get("freshness_observed_at"),
                "freshness_age_seconds": raw.get("freshness_age_seconds"),
                "freshness_ttl_seconds": raw.get("freshness_ttl_seconds"),
                "freshness_reason": raw.get("freshness_reason"),
                "schema_version": raw.get("schema_version"),
                "seller": raw.get("seller"),
                "delivery_text": raw.get("delivery_text"),
                "fulfillment": raw.get("fulfillment", "local_or_unmarked"),
                "availability": raw.get("availability", ""),
                "parse_warnings": list(raw.get("parse_warnings", raw.get("warnings", ())) or ()),
                "match_notes": raw.get("match_notes", ""),
                "promo_text": raw.get("promo_text"),
                "original_price": raw.get("original_price"),
                "promotion_evidence": raw.get("promotion_evidence"),
                "promotion_model_status": _promotion_model_status(raw),
                **_assignment_package_fields(
                    raw,
                    effective_quantity,
                    demand_quantity=item.overrides.get("demand_quantity"),
                    demand_unit=item.overrides.get("demand_unit"),
                    suppress_coverage=_suppress_assignment_coverage(
                        item, raw, quantity_source,
                    ),
                ),
                **_additional_spend_assignment_fields(raw),
            })
        orders = []
        for group, lines in sorted(order_groups.items()):
            candidate = next(item[1] for item in assignment if item[1].order_group == group)
            scenario = _scenario_for(candidate, scenario_map)
            if not scenario:
                plan_warnings.append(
                    f"{candidate.merchant}: No scenario. Estimate excludes taxes and fees."
                )
            orders.append({
                "id": f"order_{_slug(group)}",
                "label": str(candidate.raw.get("order_label") or f"{candidate.platform} / {candidate.merchant}"),
                "scenario": scenario,
                "basket": {"as_of": basket.get("as_of"), "lines": lines},
            })
        store_labels = sorted({row["merchant"] for row in assignment_rows})
        if len(store_labels) == 1:
            plan_label = f"Single order from {store_labels[0]}"
        else:
            plan_label = "Split order from " + " + ".join(store_labels)
        raw_plans.append({
            "id": f"auto_{ordinal:04d}",
            "label": plan_label,
            "as_of": basket.get("as_of"),
            "orders": orders,
            "assignments": assignment_rows,
            "stores": sorted({row["merchant_id"] for row in assignment_rows}),
            "store_labels": store_labels,
            "warnings": list(dict.fromkeys(plan_warnings)),
        })

    ranked = compare_plans(raw_plans, on=on or basket.get("as_of"))
    by_id = {plan["id"]: plan for plan in raw_plans}
    global_warnings = list(dict.fromkeys(warning_set))
    if promotion_not_modeled:
        global_warnings.append(_PROMOTION_NOT_MODELED_WARNING)
    if truncated:
        global_warnings.append(
            f"Checked only {max_combinations} of {combination_count} combinations."
        )
    for result in ranked:
        source = by_id[result["id"]]
        result["assignments"] = source["assignments"]
        result["stores"] = source["stores"]
        result["store_labels"] = source["store_labels"]
        result.update(_additional_spend_result_fields(
            additional_spend, additional_spend_audit, source["assignments"],
        ))
        result["combination_count"] = combination_count
        result["displayed_price_optimality_proven"] = not truncated
        result["displayed_price_optimality_scope"] = (
            "enumerated_supplied_candidates_for_displayed_snapshot_current_prices"
            + ("; candidate_combinations_truncated" if truncated else "")
        )
        result["payment_optimality_proven"] = not truncated and not promotion_not_modeled
        if truncated:
            result["payment_optimality_scope"] = (
                "unproven_due_to_candidate_combination_truncation"
                + ("; promotions_not_modeled" if promotion_not_modeled else "")
            )
        elif promotion_not_modeled:
            result["payment_optimality_scope"] = _PROMOTION_PAYMENT_SCOPE
        else:
            result["payment_optimality_scope"] = (
                "enumerated_supplied_candidates_under_supplied_payment_scenarios"
            )
        if promotion_not_modeled:
            result["optimality_scope"] = (
                "enumerated_supplied_candidates_for_displayed_snapshot_current_prices; "
                "promotions_not_modeled"
                + ("; candidate_combinations_truncated" if truncated else "")
            )
        result["warnings"] = list(dict.fromkeys([
            *result.get("warnings", ()),
            *source.get("warnings", ()),
            *global_warnings,
        ]))
    return ranked[:max_plans]


def _exact_candidate_state(item: _Item, candidate: _Candidate) -> _ExactCandidateState:
    raw = candidate.raw
    if item.overrides.get("discounts") or raw.get("discounts"):
        raise ValueError("exact planner does not support candidate-specific line discounts")
    effective_quantity, quantity_source = _effective_purchase_quantity(item, raw)
    if not effective_quantity.is_finite() or effective_quantity <= 0:
        raise ValueError(f"candidate {item.canonical_id} has invalid purchase_quantity: {effective_quantity!r}")
    rounded_unit_price = candidate.unit_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    gross = (rounded_unit_price * effective_quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    gross_cents = int(gross * 100)
    tax_code = str(raw.get("tax_code", item.overrides.get("tax_code", "grocery")))
    price_text = f"{rounded_unit_price:.2f}"
    return _ExactCandidateState(
        effective_quantity=effective_quantity,
        quantity_source=quantity_source,
        price_text=price_text,
        gross_cents=gross_cents,
        tax_code=tax_code,
    )


def _exact_candidate_description(item: _Item, candidate: _Candidate) -> str:
    raw = candidate.raw
    # An auto-resolved basket can use one seed group while the planner chooses
    # a different sibling SKU.  Prefer that candidate's own localized/source
    # description so quote lines and checkout handoff never label Baby Back as
    # another store's rib product.  Legacy hand-authored candidates without a
    # description still inherit the requested item label.
    return next(
        (
            str(raw.get(field)).strip()
            for field in ("description", "name", "source_title", "title")
            if raw.get(field) not in (None, "") and str(raw.get(field)).strip()
        ),
        item.description or item.canonical_id,
    )


def _exact_candidate_audit_projection(
    item: _Item,
    candidate: _Candidate,
    state: _ExactCandidateState,
) -> dict[str, Any]:
    """Build only the fields needed by candidate-comparison evidence."""

    return {
        "description": _exact_candidate_description(item, candidate),
        "unit_price": state.price_text,
        "quantity": state.effective_quantity,
        "quantity_source": state.quantity_source,
        "purchase_quantity_floor": item.overrides.get("purchase_quantity_floor"),
        **_assignment_package_fields(
            candidate.raw,
            state.effective_quantity,
            demand_quantity=item.overrides.get("demand_quantity"),
            demand_unit=item.overrides.get("demand_unit"),
            suppress_coverage=_suppress_assignment_coverage(
                item, candidate.raw, state.quantity_source,
            ),
        ),
        **_additional_spend_assignment_fields(candidate.raw),
    }


def _exact_candidate_line(item: _Item, candidate: _Candidate) -> tuple[dict[str, Any], dict[str, Any], int, str]:
    raw = candidate.raw
    state = _exact_candidate_state(item, candidate)
    candidate_description = _exact_candidate_description(item, candidate)
    line = {
        "id": str(raw.get("offer_id", raw.get("id", candidate.offer_id))),
        "canonical_id": item.canonical_id,
        "description": candidate_description,
        "unit_price": state.price_text,
        "quantity": state.effective_quantity,
        "tax_code": state.tax_code,
    }
    assignment = {
        "canonical_id": item.canonical_id,
        "quantity": str(state.effective_quantity),
        "quantity_source": state.quantity_source,
        "quantity_uncertainty": _quantity_uncertainty(
            state.quantity_source,
            raw.get("price_semantics"),
            raw.get("package_measure_semantics"),
        ),
        "demand_quantity": item.overrides.get("demand_quantity"),
        "demand_unit": item.overrides.get("demand_unit"),
        "quantity_basis": item.overrides.get("quantity_basis"),
        "quantity_confidence": item.overrides.get("quantity_confidence"),
        "quantity_semantics": item.overrides.get("quantity_semantics"),
        "quantity_model": item.overrides.get("quantity_model"),
        "source": item.overrides.get("source"),
        "confidence": item.overrides.get("confidence"),
        "yield_factor": item.overrides.get("yield_factor"),
        "servings": item.overrides.get("servings"),
        "edible_fraction": item.overrides.get("edible_fraction"),
        "waste": item.overrides.get("waste"),
        "requested_quantity": item.overrides.get("requested_quantity"),
        "requested_unit": item.overrides.get("requested_unit"),
        "purchase_quantity_floor": item.overrides.get("purchase_quantity_floor"),
        "requirement_key": item.overrides.get("requirement_key"),
        "requested_name": item.overrides.get("requested_name"),
        "recipe_uses": list(item.overrides.get("recipe_uses", ()) or ()),
        "demands": list(item.overrides.get("demands", ()) or ()),
        "source_id": raw.get("source_id"),
        "merchant_id": candidate.merchant_id,
        "merchant": candidate.merchant,
        "platform": candidate.platform,
        "order_group": candidate.order_group,
        "offer_id": candidate.offer_id,
        "unit_price": state.price_text,
        "description": line["description"],
        "match_status": raw.get("match_status", raw.get("status")),
        "source_ref": raw.get("source_ref"),
        "source_title": raw.get("source_title", raw.get("title")),
        "external_id": raw.get("external_id"),
        "sku": raw.get("sku"),
        "source_url": raw.get("source_url"),
        "store_id": raw.get("store_id"),
        "location_id": raw.get("location_id"),
        "location_name": raw.get("location_name"),
        "fetched_at": raw.get("fetched_at"),
        "freshness_status": raw.get("freshness_status"),
        "freshness_observed_at": raw.get("freshness_observed_at"),
        "freshness_age_seconds": raw.get("freshness_age_seconds"),
        "freshness_ttl_seconds": raw.get("freshness_ttl_seconds"),
        "freshness_reason": raw.get("freshness_reason"),
        "schema_version": raw.get("schema_version"),
        "seller": raw.get("seller"),
        "delivery_text": raw.get("delivery_text"),
        "fulfillment": raw.get("fulfillment", "local_or_unmarked"),
        "availability": raw.get("availability", ""),
        "parse_warnings": list(raw.get("parse_warnings", raw.get("warnings", ())) or ()),
        "match_notes": raw.get("match_notes", ""),
        "promo_text": raw.get("promo_text"),
        "original_price": raw.get("original_price"),
        "promotion_evidence": raw.get("promotion_evidence"),
        "promotion_model_status": _promotion_model_status(raw),
        **_assignment_package_fields(
            raw,
            state.effective_quantity,
            demand_quantity=item.overrides.get("demand_quantity"),
            demand_unit=item.overrides.get("demand_unit"),
            suppress_coverage=_suppress_assignment_coverage(
                item, raw, state.quantity_source,
            ),
        ),
    }
    assignment.update(_additional_spend_assignment_fields(raw))
    return line, assignment, state.gross_cents, state.tax_code


def _candidate_comparison_identity(
    *,
    canonical_id: Any,
    merchant_id: Any,
    order_group: Any,
    offer_id: Any,
    unit_price: Any,
    source_ref: Any = None,
    raw_evidence: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Return the stable in-memory key used to mark a selected candidate.

    ``offer_id`` is normally a stable source identity, but retaining the
    merchant/order-group, price and source reference prevents an old snapshot
    row with a reused identifier from being marked selected accidentally.
    This key is deliberately kept out of the public response.
    """

    def evidence_text(value: Any) -> str:
        if isinstance(value, Mapping):
            return "{" + ",".join(
                f"{key!s}:{evidence_text(child)}"
                for key, child in sorted(value.items(), key=lambda row: str(row[0]))
            ) + "}"
        if isinstance(value, (list, tuple)):
            return "[" + ",".join(evidence_text(child) for child in value) + "]"
        if isinstance(value, (set, frozenset)):
            return "{" + ",".join(sorted(evidence_text(child) for child in value)) + "}"
        return f"{type(value).__name__}:{value!s}"

    return (
        str(canonical_id or ""),
        str(merchant_id or ""),
        str(order_group or ""),
        str(offer_id or ""),
        str(unit_price or ""),
        str(source_ref or ""),
        evidence_text(raw_evidence or {}),
    )


def _candidate_comparison_row(
    item: _Item,
    candidate: _Candidate,
    *,
    assignment: Mapping[str, Any],
    gross_cents: int,
    tax_code: str,
) -> dict[str, Any]:
    """Build one evidence row for every candidate admitted to exact search.

    The row is an audit projection, not a new plan.  ``unit_price`` remains
    the package charge used by the quote engine; the nested/flat package and
    listed-unit fields preserve the source card's catch-weight basis.
    """

    raw = candidate.raw
    def text(value: Any) -> Any:
        """Serialize numeric evidence without leaking Decimal instances."""

        if isinstance(value, (list, tuple)):
            return [text(item) for item in value]
        if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            try:
                parsed = parse_decimal(value)
                if parsed.is_finite():
                    return format(parsed.normalize(), "f")
                return None
            except (InvalidOperation, TypeError, ValueError):
                return None
        return value

    package = {
        "price": text(assignment.get("package_price")),
        "estimated_total_price": text(assignment.get("estimated_total_price")),
        "value": text(assignment.get("package_value")),
        "unit": assignment.get("package_unit"),
        "multiplier": text(assignment.get("package_multiplier")),
        "quantity": text(assignment.get("package_quantity")),
        "measure_semantics": assignment.get("package_measure_semantics"),
        "measure_warnings": list(assignment.get("package_measure_warnings", ()) or ()),
        "raw_value": text(assignment.get("raw_package_value")),
        "raw_unit": assignment.get("raw_package_unit"),
        "unit_review": assignment.get("package_unit_review"),
        "unit_review_note": assignment.get("package_unit_review_note"),
        "count": text(assignment.get("package_count")),
        "price_semantics": assignment.get("price_semantics"),
        "value_semantics": assignment.get("package_value_semantics"),
    }
    # Keep coverage diagnostics alongside the package evidence when recipe
    # demand was supplied; absent values remain absent rather than invented.
    for field in (
        "covered_quantity",
        "covered_unit",
        "covered_quantity_min",
        "covered_quantity_max",
        "covered_quantity_range",
        "demand_quantity_normalized",
        "leftover_quantity",
        "leftover_unit",
        "coverage_gap",
        "coverage_gap_unit",
        "estimated_covered_quantity",
        "estimated_covered_unit",
        "estimated_covered_quantity_min",
        "estimated_covered_quantity_max",
        "estimated_covered_quantity_range",
        "estimated_leftover_quantity",
        "estimated_leftover_unit",
        "estimated_coverage_gap",
        "estimated_coverage_gap_unit",
    ):
        if assignment.get(field) is not None:
            package[field] = text(assignment[field])
    source_title = (
        raw.get("source_title")
        or raw.get("title")
        or raw.get("description")
        or raw.get("name")
        or item.description
        or item.canonical_id
    )
    return {
        "canonical_id": item.canonical_id,
        "offer_id": candidate.offer_id,
        "source_title": source_title,
        "description": assignment.get("description"),
        "source_id": raw.get("source_id"),
        "merchant_id": candidate.merchant_id,
        "merchant": candidate.merchant,
        "platform": candidate.platform,
        "order_group": candidate.order_group,
        "unit_price": text(assignment.get("unit_price")),
        "package": package,
        "package_price": text(assignment.get("package_price")),
        "estimated_total_price": text(assignment.get("estimated_total_price")),
        "package_value": text(assignment.get("package_value")),
        "package_unit": assignment.get("package_unit"),
        "raw_package_value": text(assignment.get("raw_package_value")),
        "raw_package_unit": assignment.get("raw_package_unit"),
        "package_multiplier": text(assignment.get("package_multiplier")),
        "package_quantity": text(assignment.get("package_quantity")),
        "package_measure_semantics": assignment.get("package_measure_semantics"),
        "package_measure_warnings": list(
            assignment.get("package_measure_warnings", ()) or ()
        ),
        "package_unit_review": assignment.get("package_unit_review"),
        "package_unit_review_note": assignment.get("package_unit_review_note"),
        "price_semantics": assignment.get("price_semantics"),
        "package_value_semantics": assignment.get("package_value_semantics"),
        "listed_unit_price": text(assignment.get("listed_unit_price")),
        "listed_unit": assignment.get("listed_unit"),
        "effective_quantity": text(assignment.get("quantity")),
        "quantity_source": assignment.get("quantity_source"),
        "purchase_quantity_floor": text(assignment.get("purchase_quantity_floor")),
        "gross": cents_to_dollars(gross_cents),
        "gross_cents": gross_cents,
        "tax_code": tax_code,
        # ``evaluated`` means the row entered exact merchant/SKU search.
        # Dimensional guards may retain a validated evidence row with
        # ``evaluated=false`` and a stable machine-readable reason.
        "evaluated": True,
        "reason": None,
        "selected": False,
        "match_status": raw.get("match_status", raw.get("status")),
        "source_ref": raw.get("source_ref"),
        "external_id": raw.get("external_id"),
        "sku": raw.get("sku"),
        "source_url": raw.get("source_url"),
        "availability": raw.get("availability", ""),
        "freshness_status": raw.get("freshness_status"),
        "freshness_observed_at": raw.get("freshness_observed_at"),
        "freshness_age_seconds": text(raw.get("freshness_age_seconds")),
        "freshness_ttl_seconds": text(raw.get("freshness_ttl_seconds")),
        "freshness_reason": raw.get("freshness_reason"),
        "location_id": raw.get("location_id"),
        "location_name": raw.get("location_name"),
        "fetched_at": raw.get("fetched_at"),
        "schema_version": raw.get("schema_version"),
        "seller": raw.get("seller"),
        "fulfillment": raw.get("fulfillment"),
        "match_notes": raw.get("match_notes"),
        "parse_warnings": list(raw.get("parse_warnings", raw.get("warnings", ())) or ()),
        "promo_text": raw.get("promo_text"),
        "original_price": text(raw.get("original_price")),
        "promotion_evidence": raw.get("promotion_evidence"),
        "promotion_model_status": _promotion_model_status(raw),
    }


def _exact_money_cents(value: Any) -> int:
    return int(parse_decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)


def _exact_plan_date(value: Any, *, field: str) -> date:
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        raise ValueError(f"{field} must be a non-empty ISO date")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid ISO date") from exc


def _zero_tip_for_every_basis(tip: Mapping[str, Any] | None) -> bool:
    if not tip:
        return True
    if not isinstance(tip, Mapping):
        return False
    if tip.get("enabled", True) is False:
        return True
    kind = str(tip.get("kind", tip.get("type", "percent"))).casefold()
    if kind in {"percent", "percentage", "discount_percent", "cashback_percent"}:
        value = tip.get("rate", tip.get("percent", 0))
    elif kind in {
        "fixed", "fixed_amount", "discount_fixed", "cashback_fixed",
        "per_unit", "fixed_per_unit", "threshold_fixed", "minimum_spend_credit",
    }:
        value = tip.get("amount", 0)
    else:
        return False
    try:
        parsed_value = parse_decimal(value)
        if not parsed_value.is_finite() or parsed_value != 0:
            return False
        floor = tip.get("minimum_amount", tip.get("floor"))
        cap = tip.get("maximum_amount", tip.get("cap"))
        parsed_floor = parse_decimal(floor) if floor is not None else None
        parsed_cap = parse_decimal(cap) if cap is not None else None
        return (
            (parsed_floor is None or (parsed_floor.is_finite() and parsed_floor <= 0))
            and (parsed_cap is None or (parsed_cap.is_finite() and parsed_cap >= 0))
        )
    except (InvalidOperation, TypeError, ValueError):
        return False


def _monotone_tail_cutoff(
    scenario: Mapping[str, Any],
    tax_codes: set[str],
) -> int | None:
    """Return the cent boundary above which lower merchandise strictly dominates.

    This intentionally recognizes only the narrow checkout model used by the
    GUI defaults. Below the boundary every reachable cent total is retained, so
    a costlier SKU that crosses a fee threshold remains eligible.
    """

    if len(tax_codes) != 1 or not _zero_tip_for_every_basis(scenario.get("tip")):
        return None
    tax_cfg = scenario.get("tax", {})
    tax_code = next(iter(tax_codes))
    try:
        tax_rate = parse_decimal(tax_cfg.get("rates", {}).get(tax_code, tax_cfg.get("default_rate", 0)))
        if not tax_rate.is_finite() or tax_rate < 0:
            return None
    except (InvalidOperation, TypeError, ValueError):
        return None

    cutoff = 0
    fixed_kinds = {"fixed", "fixed_amount"}
    merchandise_bases = {"merchandise", "discounted_merchandise", "taxable_merchandise"}
    for rule in scenario.get("rules", ()):
        if rule.get("enabled", True) is False:
            continue
        stage = str(rule.get("stage", "")).casefold()
        if stage != "fee":
            return None
        kind = str(rule.get("kind", rule.get("type", "fixed"))).casefold()
        basis = str(rule.get("basis", "discounted_merchandise"))
        if kind not in fixed_kinds or basis not in merchandise_bases:
            return None
        try:
            amount = parse_decimal(rule.get("amount", 0))
            floor = rule.get("minimum_amount", rule.get("floor"))
            cap = rule.get("maximum_amount", rule.get("cap"))
            parsed_floor = parse_decimal(floor) if floor is not None else None
            parsed_cap = parse_decimal(cap) if cap is not None else None
            if (
                not amount.is_finite()
                or amount < 0
                or (parsed_floor is not None and (not parsed_floor.is_finite() or parsed_floor < 0))
                or (parsed_cap is not None and (not parsed_cap.is_finite() or parsed_cap < 0))
            ):
                return None
            fee_tax_code = rule.get("tax_code")
            if fee_tax_code is not None:
                fee_tax_rate = parse_decimal(
                    tax_cfg.get("rates", {}).get(str(fee_tax_code), tax_cfg.get("default_rate", 0))
                )
                if not fee_tax_rate.is_finite() or fee_tax_rate < 0:
                    return None
            minimum = rule.get("minimum_basis", rule.get("min_subtotal"))
            maximum = rule.get("maximum_basis", rule.get("max_subtotal"))
            if minimum is not None:
                minimum_value = parse_decimal(minimum)
                if not minimum_value.is_finite() or minimum_value < 0:
                    return None
                cutoff = max(cutoff, _exact_money_cents(minimum_value))
            if maximum is not None:
                maximum_value = parse_decimal(maximum)
                if not maximum_value.is_finite() or maximum_value < 0:
                    return None
                cutoff = max(cutoff, _exact_money_cents(maximum_value) + 1)
        except (InvalidOperation, TypeError, ValueError):
            return None
    return max(0, cutoff)


def _fixed_fee_region_starts(scenario: Mapping[str, Any]) -> tuple[int, ...] | None:
    """Return merchandise cents where an eligible fixed-fee formula changes."""

    starts = {0}
    for rule in scenario.get("rules", ()):
        if rule.get("enabled", True) is False:
            continue
        minimum = rule.get("minimum_basis", rule.get("min_subtotal"))
        maximum = rule.get("maximum_basis", rule.get("max_subtotal"))
        if minimum is not None:
            try:
                minimum_value = parse_decimal(minimum)
            except (InvalidOperation, TypeError, ValueError):
                return None
            if not minimum_value.is_finite() or minimum_value < 0:
                return None
            starts.add(_exact_money_cents(minimum_value))
        if maximum is not None:
            try:
                maximum_value = parse_decimal(maximum)
            except (InvalidOperation, TypeError, ValueError):
                return None
            if not maximum_value.is_finite() or maximum_value < 0:
                return None
            starts.add(_exact_money_cents(maximum_value) + 1)
    return tuple(sorted(starts))


def plan_basket_exact(
    basket: Mapping[str, Any],
    candidates: Mapping[str, Any] | Iterable[Mapping[str, Any]],
    scenarios: Mapping[str, Any] | Iterable[Mapping[str, Any]] | None = None,
    *,
    on: Any = None,
    max_plans: int = 200,
    max_merchant_assignments: int = 2_000_000,
    max_merchant_search_nodes: int = 2_000_000,
    max_dp_states: int = 2_000_000,
    max_dp_transitions: int = 100_000_000,
    max_dp_amount_cents: int = 2_000_000,
    max_dp_bitset_bits: int = 50_000_000,
    deadline: float | None = None,
    _clock: Callable[[], float] | None = None,
    allowed_match_statuses: Iterable[str] = _DEFAULT_MATCH_STATUSES,
    include_unavailable: bool = False,
) -> list[dict[str, Any]]:
    """Prove the optimum by separating merchant assignment from SKU choice.

    Every item-to-order-group assignment is enumerated.  For each resulting
    merchant item subset, a memoized dynamic program enumerates all reachable
    tax-bucket merchandise states across that merchant's safe SKUs. Equal quote
    states retain one deterministic witness; a narrower default-scenario fast
    path also removes only states proven dominated above the final fee boundary.
    Unique merchant orders are quoted once; every merchant assignment is either
    scored or removed by a proven lower bound, while a bounded heap retains the
    requested globally best plans. The method is exact for candidate rows
    without line-specific discounts; order rules, taxes, fees, tips, membership
    treatment and cashback are still evaluated by the normal quotation engine.

    ``max_merchant_assignments`` bounds theoretical assignments when no proven
    merchandise lower bound is available. ``max_merchant_search_nodes`` bounds
    the actual exact branch-and-bound work when that proof path is available.
    ``max_dp_states`` bounds all simultaneously retained persistent and
    transient DP states. ``max_dp_transitions`` separately bounds cumulative
    CPU work, ``max_dp_amount_cents`` bounds the one-dimensional bitset span,
    and ``max_dp_bitset_bits`` bounds all simultaneously live frontier and
    witness-reconstruction bitsets. Recomputable subset frontiers are evicted
    before either live-state budget may be exceeded.
    ``deadline`` is an optional absolute timestamp from a monotonic clock. If it
    expires, the planner raises :class:`PlannerBudgetExceeded` and returns no
    partial result. ``_clock`` exists for deterministic deadline tests.
    ``basket.additional_spend`` has the same mandatory shop-subtotal semantics
    as :func:`plan_basket`, including its effect on exact search bounds.
    """

    if (
        max_plans < 1
        or max_merchant_assignments < 1
        or max_merchant_search_nodes < 1
        or max_dp_states < 1
        or max_dp_transitions < 1
        or max_dp_amount_cents < 1
        or max_dp_bitset_bits < 1
    ):
        raise ValueError("planner limits must be positive")
    check_deadline = _deadline_guard(deadline, _clock)
    check_deadline("input preparation")
    grouped = _candidate_rows(candidates)
    allowed = frozenset(str(value).casefold() for value in allowed_match_statuses)
    scenario_map = _scenario_map(scenarios)
    basket, additional_spend, additional_spend_audit = _expand_additional_spend(
        basket, grouped, scenario_map,
        allowed_match_statuses=allowed,
        include_unavailable=include_unavailable,
    )
    item_list = _items(basket)
    warning_set = _additional_spend_location_warnings(additional_spend_audit)
    item_groups: list[dict[str, list[_Candidate]]] = []
    raw_candidate_counts: dict[str, int] = {}
    # Keep one audit row for every candidate admitted before merchant/DP
    # pruning.  The rows are copied into each ranked result with a
    # result-specific ``selected`` marker below; they never create plans.
    candidate_comparison_rows: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    scenario_by_order_group: dict[str, Mapping[str, Any]] = {}
    candidate_state_cache: dict[tuple[int, int], _ExactCandidateState] = {}
    promotion_not_modeled = False
    for item_index, item in enumerate(item_list):
        check_deadline("candidate preparation")
        prepared, warnings = _prepare_candidates(
            item.canonical_id,
            grouped.get(item.canonical_id, []),
            allowed_match_statuses=allowed,
            include_unavailable=include_unavailable,
        )
        warning_set.extend(warnings)
        if not prepared:
            raise ValueError(f"no usable explicit candidates for {item.canonical_id}")
        staged: list[tuple[_Candidate, _ExactCandidateState, dict[str, Any]]] = []
        for candidate in prepared:
            check_deadline("candidate preparation")
            # Validate quote-state support before any pruning occurs.
            state = _exact_candidate_state(item, candidate)
            candidate_state_cache[(item_index, id(candidate))] = state
            audit_projection = _exact_candidate_audit_projection(item, candidate, state)
            staged.append((
                candidate,
                state,
                _candidate_comparison_row(
                    item,
                    candidate,
                    assignment=audit_projection,
                    gross_cents=state.gross_cents,
                    tax_code=state.tax_code,
                ),
            ))

        search_candidates, dimensionally_excluded = _dimensionally_eligible_candidates(
            item,
            prepared,
            [state.quantity_source for _candidate, state, _audit_row in staged],
        )
        search_candidate_ids = {id(candidate) for candidate in search_candidates}
        if any(
            _promotion_model_status(candidate.raw) == _PROMOTION_NOT_MODELED_STATUS
            for candidate in search_candidates
        ):
            promotion_not_modeled = True
        by_group: dict[str, list[_Candidate]] = {}
        for candidate, _state, comparison_row in staged:
            if id(candidate) in dimensionally_excluded:
                comparison_row["evaluated"] = False
                comparison_row["reason"] = "unquotable_dimension"
            if candidate.raw.get("is_additional_spend") is not True:
                candidate_comparison_rows.append((
                    _candidate_comparison_identity(
                        canonical_id=item.canonical_id,
                        merchant_id=candidate.merchant_id,
                        order_group=candidate.order_group,
                        offer_id=candidate.offer_id,
                        unit_price=f"{candidate.unit_price.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}",
                        source_ref=candidate.raw.get("source_ref"),
                        raw_evidence=candidate.raw,
                    ),
                    comparison_row,
                ))
            if id(candidate) not in search_candidate_ids:
                continue
            scenario = _scenario_for(candidate, scenario_map)
            existing_scenario = scenario_by_order_group.get(candidate.order_group)
            if existing_scenario is not None and existing_scenario != scenario:
                raise ValueError(f"order group {candidate.order_group} has conflicting scenarios")
            scenario_by_order_group[candidate.order_group] = scenario
            by_group.setdefault(candidate.order_group, []).append(candidate)
        for values in by_group.values():
            values.sort(key=lambda candidate: candidate.sort_key)
        item_groups.append(dict(sorted(by_group.items())))
        if not any(candidate.raw.get("is_additional_spend") is True for candidate in prepared):
            raw_candidate_counts[item.canonical_id] = len(prepared)

    if promotion_not_modeled:
        warning_set.append(_PROMOTION_NOT_MODELED_WARNING)

    raw_quote_on = on if on is not None else basket.get("as_of")
    quote_on = (
        _exact_plan_date(raw_quote_on, field="on/basket.as_of")
        if raw_quote_on is not None
        else None
    )
    if quote_on is None:
        raw_scenario_dates = [
            scenario["as_of"]
            for scenario in scenario_by_order_group.values()
            if scenario.get("as_of") is not None
        ]
        scenario_dates = {
            _exact_plan_date(value, field="scenario.as_of")
            for value in raw_scenario_dates
        }
        has_undated_scenario = any(
            scenario.get("as_of") is None
            for scenario in scenario_by_order_group.values()
        )
        if len(scenario_dates) > 1 or (scenario_dates and has_undated_scenario):
            raise ValueError("exact planner requires explicit on or basket.as_of for mixed scenario dates")
        quote_on = next(iter(scenario_dates), date.today())

    merchant_assignment_count = 1
    for groups in item_groups:
        check_deadline("counting merchant combinations")
        merchant_assignment_count *= len(groups)
    assignment_id_width = max(6, len(str(merchant_assignment_count)))

    order_witness_cache: dict[tuple[str, tuple[int, ...]], _ExactOrderWitness] = {}
    score_cache: dict[tuple[str, tuple[tuple[str, int], ...]], tuple[int, int]] = {}
    dp_state_count = 0
    dp_transition_count = 0
    dp_work_unit_count = 0
    dp_peak_live_state_count = 1
    dp_peak_live_bit_count = 1
    bitset_order_count = 0
    bitset_fallback_order_count = 0
    mapping_order_count = 0
    tail_dominated_transition_count = 0
    monotone_tail_cutoffs: dict[str, int] = {}
    monotone_tail_eligible_order_count = 0
    full_state_order_count = 0
    option_projection_cache: dict[
        tuple[str, int],
        tuple[tuple[int, str, _Candidate], ...],
    ] = {}
    bitset_subset_cache: OrderedDict[tuple[str, tuple[int, ...]], int] = OrderedDict()
    # A finite family of Lagrangian lower bounds couples the merchandise still
    # to buy with the fees of orders already opened.  The zero multiplier is
    # the independent-order bound; larger multipliers retain more of the
    # remaining merchandise cost without double-counting threshold spending.
    merchant_bound_weights = (0, 50, 75, 90, 95, 98, 100)
    relaxed_order_lower_bound_cache: dict[
        tuple[str, int], tuple[tuple[int, int], ...],
    ] = {}
    cached_frontier_state_count = 0
    cached_frontier_bit_count = 0
    cached_frontier_eviction_count = 0
    protected_frontier_keys: set[tuple[str, tuple[int, ...]]] = set()

    def reserve_persistent_capacity(
        *,
        additional_states: int = 0,
        additional_bits: int = 0,
        transient_states: int = 0,
        transient_bits: int = 0,
    ) -> None:
        """Evict recomputable frontiers before enforcing persistent budgets."""

        nonlocal cached_frontier_bit_count, cached_frontier_eviction_count
        nonlocal cached_frontier_state_count
        while bitset_subset_cache and (
            len(score_cache)
            + len(order_witness_cache)
            + len(relaxed_order_lower_bound_cache)
            + cached_frontier_state_count
            + additional_states
            + transient_states
            > max_dp_states
            or cached_frontier_bit_count
            + additional_bits
            + transient_bits
            > max_dp_bitset_bits
        ):
            victim = next(
                (key for key in bitset_subset_cache if key not in protected_frontier_keys),
                None,
            )
            if victim is None:
                break
            evicted = bitset_subset_cache.pop(victim)
            cached_frontier_state_count -= evicted.bit_count()
            cached_frontier_bit_count -= max(1, evicted.bit_length())
            cached_frontier_eviction_count += 1
        if (
            len(score_cache)
            + len(order_witness_cache)
            + len(relaxed_order_lower_bound_cache)
            + cached_frontier_state_count
            + additional_states
            + transient_states
            > max_dp_states
        ):
            raise PlannerBudgetExceeded(
                f"Exact search exceeded {max_dp_states} simultaneous states."
            )
        if (
            cached_frontier_bit_count
            + additional_bits
            + transient_bits
            > max_dp_bitset_bits
        ):
            raise PlannerBudgetExceeded(
                f"Exact search exceeded {max_dp_bitset_bits} simultaneous bitset bits."
            )

    def record_live_peak(
        *,
        transient_states: int = 0,
        transient_bits: int = 0,
    ) -> None:
        nonlocal dp_peak_live_bit_count, dp_peak_live_state_count
        dp_peak_live_state_count = max(
            dp_peak_live_state_count,
            len(score_cache)
            + len(order_witness_cache)
            + len(relaxed_order_lower_bound_cache)
            + cached_frontier_state_count
            + transient_states,
        )
        dp_peak_live_bit_count = max(
            dp_peak_live_bit_count,
            cached_frontier_bit_count + transient_bits,
        )

    def candidate_state(item_index: int, candidate: _Candidate) -> _ExactCandidateState:
        key = (item_index, id(candidate))
        if key not in candidate_state_cache:
            check_deadline("candidate states")
            candidate_state_cache[key] = _exact_candidate_state(item_list[item_index], candidate)
        return candidate_state_cache[key]

    def projected_options(
        order_group: str,
        item_index: int,
    ) -> tuple[tuple[int, str, _Candidate], ...]:
        key = (order_group, item_index)
        cached = option_projection_cache.get(key)
        if cached is not None:
            return cached
        unique_states: dict[tuple[int, str], _Candidate] = {}
        for candidate in item_groups[item_index][order_group]:
            state = candidate_state(item_index, candidate)
            unique_states.setdefault((state.gross_cents, state.tax_code), candidate)
        projected = tuple(
            (gross_cents, tax_code, candidate)
            for (gross_cents, tax_code), candidate in unique_states.items()
        )
        option_projection_cache[key] = projected
        return projected

    def cached_state_score(
        order_group: str,
        state: tuple[tuple[str, int], ...],
        *,
        transient_states: int = 0,
    ) -> tuple[int, int]:
        score_key = (order_group, state)
        cached = score_cache.get(score_key)
        if cached is not None:
            return cached
        check_deadline("quoting states")
        reserve_persistent_capacity(
            additional_states=1,
            transient_states=transient_states,
        )
        lines = [
            {
                "id": f"state_{index}",
                "description": tax_code,
                "quantity": 1,
                "unit_price": f"{Decimal(cents) / 100:.2f}",
                "tax_code": tax_code,
            }
            for index, (tax_code, cents) in enumerate(state, 1)
        ]
        quote = quote_basket(
            {"as_of": basket.get("as_of"), "lines": lines},
            scenario_by_order_group.get(order_group, {}),
            on=quote_on,
        )
        check_deadline("quoting states")
        score_cache[score_key] = (quote.expected_net_cents, quote.charged_cents)
        record_live_peak(transient_states=transient_states)
        return score_cache[score_key]

    def advance_bitset(
        reachable: int,
        options: Sequence[tuple[int, str, _Candidate]],
        tail_cutoff: int | None,
        *,
        phase: str,
        record_audit: bool = True,
        persistent_input_key: tuple[str, tuple[int, ...]] | None = None,
        transient_states: int = 0,
        transient_bits: int = 0,
    ) -> int:
        nonlocal dp_peak_live_state_count, dp_state_count, dp_transition_count
        nonlocal dp_work_unit_count, tail_dominated_transition_count
        check_deadline(phase)
        previous_count = reachable.bit_count()
        if record_audit:
            dp_transition_count += previous_count * len(options)
        input_bit_length = max(1, reachable.bit_length())
        output_word_counts = [
            max(1, (input_bit_length + gross_cents + 63) // 64)
            for gross_cents, _, _ in options
        ]
        maximum_output_words = max(output_word_counts)
        maximum_output_bits = max(
            input_bit_length + gross_cents
            for gross_cents, _, _ in options
        )
        maximum_output_states = min(
            previous_count * len(options),
            maximum_output_bits,
        )
        if persistent_input_key is not None:
            protected_frontier_keys.add(persistent_input_key)
        try:
            reserve_persistent_capacity(
                additional_states=maximum_output_states,
                additional_bits=maximum_output_bits,
                transient_states=transient_states,
                transient_bits=transient_bits,
            )
        except Exception:
            if persistent_input_key is not None:
                protected_frontier_keys.discard(persistent_input_key)
            raise
        if record_audit:
            dp_work_unit_count += 2 * sum(output_word_counts) + 6 * maximum_output_words
            if dp_work_unit_count > max_dp_transitions:
                raise PlannerBudgetExceeded(
                    f"Exact search exceeded {max_dp_transitions} transitions."
                )
        next_reachable = 0
        for gross_cents, _, _ in options:
            check_deadline(phase)
            next_reachable |= reachable << gross_cents
        before_pruning = next_reachable.bit_count()
        if tail_cutoff is not None and tail_cutoff < next_reachable.bit_length():
            below_mask = (1 << tail_cutoff) - 1 if tail_cutoff else 0
            below_tail = next_reachable & below_mask
            tail_bits = next_reachable >> tail_cutoff
            if tail_bits:
                lowest_tail_offset = (tail_bits & -tail_bits).bit_length() - 1
                next_reachable = below_tail | (1 << (tail_cutoff + lowest_tail_offset))
            else:
                next_reachable = below_tail
        next_count = next_reachable.bit_count()
        if record_audit:
            tail_dominated_transition_count += max(0, before_pruning - next_count)
        record_live_peak(
            transient_states=transient_states + next_count,
            transient_bits=transient_bits + max(1, next_reachable.bit_length()),
        )
        if record_audit:
            dp_state_count += next_count
        if persistent_input_key is not None:
            protected_frontier_keys.discard(persistent_input_key)
        return next_reachable

    def cached_subset_frontier(
        order_group: str,
        indices: tuple[int, ...],
        tail_cutoff: int | None,
    ) -> int:
        nonlocal cached_frontier_bit_count, cached_frontier_state_count
        fixed_indices = fixed_indices_by_group.get(order_group, ())
        fixed_set = fixed_index_sets_by_group.get(order_group, frozenset())
        variable_indices = tuple(index for index in indices if index not in fixed_set)
        cache_key = (order_group, variable_indices)
        cached = bitset_subset_cache.get(cache_key)
        if cached is not None:
            bitset_subset_cache.move_to_end(cache_key)
            return cached
        if variable_indices:
            parent_key = (order_group, variable_indices[:-1])
            reachable = cached_subset_frontier(
                order_group,
                tuple((*fixed_indices, *variable_indices[:-1])),
                tail_cutoff,
            )
            reachable = advance_bitset(
                reachable,
                projected_options(order_group, variable_indices[-1]),
                tail_cutoff,
                phase="bitset subset search",
                persistent_input_key=parent_key,
            )
        else:
            reachable = 1
            for item_index in fixed_indices:
                input_states = reachable.bit_count()
                input_bits = max(1, reachable.bit_length())
                reachable = advance_bitset(
                    reachable,
                    projected_options(order_group, item_index),
                    tail_cutoff,
                    phase="bitset base search",
                    transient_states=input_states,
                    transient_bits=input_bits,
                )
        retained_states = reachable.bit_count()
        retained_bits = max(1, reachable.bit_length())
        if not variable_indices and not fixed_indices:
            reserve_persistent_capacity(
                additional_states=retained_states,
                additional_bits=retained_bits,
            )
        bitset_subset_cache[cache_key] = reachable
        cached_frontier_state_count += retained_states
        cached_frontier_bit_count += retained_bits
        record_live_peak()
        return reachable

    def best_order(order_group: str, indices: tuple[int, ...]) -> _ExactOrderWitness:
        nonlocal bitset_fallback_order_count, bitset_order_count
        nonlocal dp_peak_live_state_count, dp_state_count, dp_transition_count
        nonlocal dp_work_unit_count, mapping_order_count
        nonlocal full_state_order_count, monotone_tail_eligible_order_count, tail_dominated_transition_count
        cache_key = (order_group, indices)
        cached = order_witness_cache.get(cache_key)
        if cached is not None:
            return cached
        check_deadline("order search")
        order_warnings: list[str] = []
        candidate_lists = [item_groups[index][order_group] for index in indices]
        scenario = scenario_by_order_group.get(order_group, {})
        if not scenario and candidate_lists:
            # An empty scenario is a deliberate uncertainty boundary. Keep the
            # shelf-price fallback usable for legacy callers, but never let it
            # masquerade as a verified delivered-cost comparison.
            order_warnings.append(
                f"{candidate_lists[0][0].merchant}: No scenario. Estimate excludes taxes and fees."
            )
        membership_mode = str(scenario.get("membership", {}).get("mode", "sunk")).casefold()
        if membership_mode not in {"sunk", "none"}:
            raise ValueError("exact planner requires sunk or none membership treatment")
        if str(scenario.get("tax", {}).get("rounding", "aggregate")).casefold() == "line":
            raise ValueError("exact planner requires aggregate tax rounding")
        tax_codes = {
            candidate_state(item_index, candidate).tax_code
            for item_index, values in zip(indices, candidate_lists)
            for candidate in values
        }
        has_order_discount = any(
            rule.get("enabled", True) is not False
            and str(rule.get("stage", "")).casefold() in {"order_discount", "discount"}
            for rule in scenario.get("rules", ())
        )
        if has_order_discount and len(tax_codes) > 1:
            raise ValueError("exact planner cannot prove multi-tax-code order discount allocation")
        tail_cutoff = _monotone_tail_cutoff(scenario, tax_codes)
        fee_region_starts = _fixed_fee_region_starts(scenario) if tail_cutoff is not None else ()
        if tail_cutoff is not None:
            monotone_tail_cutoffs[order_group] = tail_cutoff
            monotone_tail_eligible_order_count += 1
        else:
            full_state_order_count += 1
        def state_score(state: tuple[tuple[str, int], ...]) -> tuple[int, int]:
            return cached_state_score(order_group, state)

        option_rows: list[list[tuple[int, str, _Candidate]]] = []
        minimum_gross_by_position: list[int] = []
        for item_index in indices:
            check_deadline("candidate merge")
            options = list(projected_options(order_group, item_index))
            option_rows.append(options)
            minimum_gross_by_position.append(min(gross for gross, _, _ in options))

        maximum_reachable_gross = 0
        retained_prefix_bit_budget = 1
        for options in option_rows:
            check_deadline("budget estimate")
            maximum_reachable_gross += max(gross for gross, _, _ in options)
            retained_prefix_bit_budget += maximum_reachable_gross + 1
        use_bitset = (
            len(tax_codes) == 1
            and maximum_reachable_gross <= max_dp_amount_cents
            and retained_prefix_bit_budget <= max_dp_bitset_bits
        )

        if use_bitset:
            bitset_order_count += 1
            tax_code = next(iter(tax_codes))
            reachable = cached_subset_frontier(order_group, indices, tail_cutoff)

            reachable_sums: list[int] = []
            if fee_region_starts:
                # For the already-proved fixed-fee scenario, quote/tax totals
                # are nondecreasing between fee boundaries.  Therefore only
                # the lowest reachable merchandise amount in each region can
                # win; all higher amounts in that same region are dominated.
                for position, start in enumerate(fee_region_starts):
                    check_deadline("bitset state scan")
                    shifted = reachable >> start
                    if not shifted:
                        continue
                    lowest_bit = shifted & -shifted
                    cents = start + lowest_bit.bit_length() - 1
                    end = (
                        fee_region_starts[position + 1]
                        if position + 1 < len(fee_region_starts)
                        else None
                    )
                    if end is None or cents < end:
                        reachable_sums.append(cents)
            else:
                remaining_bits = reachable
                while remaining_bits:
                    if not (len(reachable_sums) & 1023):
                        check_deadline("bitset state scan")
                    lowest_bit = remaining_bits & -remaining_bits
                    reachable_sums.append(lowest_bit.bit_length() - 1)
                    remaining_bits ^= lowest_bit
            fixed_set = fixed_index_sets_by_group.get(order_group, frozenset())
            frontier_key = (
                order_group,
                tuple(index for index in indices if index not in fixed_set),
            )
            protected_frontier_keys.add(frontier_key)
            try:
                best_sum = min(
                    reachable_sums,
                    key=lambda cents: (state_score(((tax_code, cents),)), cents),
                )
            finally:
                protected_frontier_keys.discard(frontier_key)
            best_state = ((tax_code, best_sum),)
            selected = None
            del reachable, reachable_sums
        else:
            if len(tax_codes) == 1:
                bitset_fallback_order_count += 1
            mapping_order_count += 1
            minimum_remaining_gross = sum(minimum_gross_by_position)
            states: dict[tuple[tuple[str, int], ...], tuple[_Candidate, ...]] = {(): ()}
            for options, item_minimum_gross in zip(option_rows, minimum_gross_by_position):
                check_deadline("mapping search")
                minimum_remaining_gross -= item_minimum_gross
                layer_tail_cutoff = (
                    max(0, tail_cutoff - minimum_remaining_gross)
                    if tail_cutoff is not None
                    else None
                )
                next_states: dict[tuple[tuple[str, int], ...], tuple[_Candidate, ...]] = {}
                tail_state: tuple[tuple[str, int], ...] | None = None
                tail_witness: tuple[_Candidate, ...] | None = None
                for state, witness in states.items():
                    check_deadline("mapping search")
                    base = dict(state)
                    for gross_cents, tax_code, candidate in options:
                        check_deadline("mapping search")
                        dp_transition_count += 1
                        dp_work_unit_count += 1
                        if dp_work_unit_count > max_dp_transitions:
                            raise PlannerBudgetExceeded(
                                f"Exact search exceeded {max_dp_transitions} transitions."
                            )
                        updated = dict(base)
                        updated[tax_code] = updated.get(tax_code, 0) + gross_cents
                        signature = tuple(sorted(updated.items()))
                        if layer_tail_cutoff is not None and signature[0][1] >= layer_tail_cutoff:
                            if tail_state is None or signature < tail_state:
                                if tail_state is not None and signature != tail_state:
                                    tail_dominated_transition_count += 1
                                tail_state = signature
                                tail_witness = (*witness, candidate)
                            elif signature != tail_state:
                                tail_dominated_transition_count += 1
                            continue
                        if signature not in next_states:
                            live_state_count = len(states) + len(next_states) + (1 if tail_state is not None else 0) + 1
                            reserve_persistent_capacity(transient_states=live_state_count)
                            record_live_peak(transient_states=live_state_count)
                            next_states[signature] = (*witness, candidate)
                if tail_state is not None and tail_witness is not None:
                    next_states[tail_state] = tail_witness
                live_state_count = len(states) + len(next_states)
                reserve_persistent_capacity(transient_states=live_state_count)
                record_live_peak(transient_states=live_state_count)
                states = next_states
                dp_state_count += len(states)
            retained_mapping_states = len(states)
            best_state = min(
                states,
                key=lambda state: (
                    cached_state_score(
                        order_group,
                        state,
                        transient_states=retained_mapping_states,
                    ),
                    state,
                ),
            )
            selected = states[best_state]
            del states
        best_score = state_score(best_state)
        reserve_persistent_capacity(additional_states=1)
        witness = _ExactOrderWitness(
            order_group=order_group,
            indices=indices,
            selected=selected,
            state=best_state,
            score=best_score,
            warnings=tuple(dict.fromkeys(order_warnings)),
            scenario=scenario,
        )
        order_witness_cache[cache_key] = witness
        record_live_peak()
        return witness

    materialized_order_cache: dict[
        tuple[str, tuple[int, ...]],
        tuple[
            dict[str, Any],
            list[dict[str, Any]],
            Any,
            tuple[tuple[int, _Candidate], ...],
        ],
    ] = {}

    def reconstruct_selected(witness: _ExactOrderWitness) -> tuple[_Candidate, ...]:
        if witness.selected is not None:
            return witness.selected
        if len(witness.state) != 1:
            raise RuntimeError("exact planner bitset witness has invalid tax state")
        target_sum = witness.state[0][1]
        option_rows = [
            projected_options(witness.order_group, item_index)
            for item_index in witness.indices
        ]
        minimum_remaining_gross = sum(
            min(gross for gross, _, _ in options)
            for options in option_rows
        )
        tail_cutoff = _monotone_tail_cutoff(
            witness.scenario,
            {witness.state[0][0]},
        )
        def prefix_frontier(end: int) -> int:
            reachable = 1
            remaining_gross = minimum_remaining_gross
            for options in option_rows[:end]:
                remaining_gross -= min(gross for gross, _, _ in options)
                layer_tail_cutoff = (
                    max(0, tail_cutoff - remaining_gross)
                    if tail_cutoff is not None
                    else None
                )
                reachable = advance_bitset(
                    reachable,
                    options,
                    layer_tail_cutoff,
                    phase="bitset witness reconstruction",
                    record_audit=False,
                    transient_states=reachable.bit_count(),
                    transient_bits=max(1, reachable.bit_length()),
                )
            return reachable

        selected_rows: list[_Candidate | None] = [None] * len(option_rows)
        for position in range(len(option_rows) - 1, -1, -1):
            previous = prefix_frontier(position)
            for gross_cents, _, candidate in option_rows[position]:
                prior_sum = target_sum - gross_cents
                if prior_sum >= 0 and ((previous >> prior_sum) & 1):
                    selected_rows[position] = candidate
                    target_sum = prior_sum
                    break
            if selected_rows[position] is None:
                raise RuntimeError("exact planner bitset witness reconstruction failed")
        if target_sum != 0:
            raise RuntimeError("exact planner bitset witness reconstruction mismatch")
        return tuple(candidate for candidate in selected_rows if candidate is not None)

    def materialize_order(
        witness: _ExactOrderWitness,
    ) -> tuple[
        dict[str, Any],
        list[dict[str, Any]],
        Any,
        tuple[tuple[int, _Candidate], ...],
    ]:
        cache_key = (witness.order_group, witness.indices)
        cached = materialized_order_cache.get(cache_key)
        if cached is not None:
            return cached
        check_deadline("order assembly")
        lines: list[dict[str, Any]] = []
        assignments: list[dict[str, Any]] = []
        actual_state: dict[str, int] = {}
        selected = reconstruct_selected(witness)
        order_warnings = list(witness.warnings)
        for item_index, candidate in zip(witness.indices, selected):
            line, assignment, gross_cents, tax_code = _exact_candidate_line(
                item_list[item_index], candidate,
            )
            lines.append(line)
            assignments.append(assignment)
            actual_state[tax_code] = actual_state.get(tax_code, 0) + gross_cents
            state = candidate_state(item_index, candidate)
            order_warnings.extend(_quantity_warning_messages(
                item_list[item_index],
                state.quantity_source,
                candidate.raw.get("price_semantics"),
                candidate.raw.get("package_measure_semantics"),
                candidate.raw.get("package_unit_review"),
            ))
        if tuple(sorted(actual_state.items())) != witness.state:
            raise RuntimeError("exact planner witness-state mismatch; refused to claim an optimum")
        first = selected[0]
        order = {
            "id": f"order_{_slug(witness.order_group)}",
            "label": str(first.raw.get("order_label") or f"{first.platform} / {first.merchant}"),
            "scenario": witness.scenario,
            "basket": {"as_of": basket.get("as_of"), "lines": lines},
            "warnings": list(dict.fromkeys(order_warnings)),
        }
        quote = quote_basket(order["basket"], witness.scenario, on=quote_on)
        check_deadline("order totals")
        if (quote.expected_net_cents, quote.charged_cents) != witness.score:
            raise RuntimeError("exact planner quote-state mismatch; refused to claim an optimum")
        materialized_order_cache[cache_key] = (
            order,
            assignments,
            quote,
            tuple(zip(witness.indices, selected)),
        )
        return materialized_order_cache[cache_key]

    ranked_heap: list[tuple[int, int, int, dict[str, Any]]] = []
    group_choices = [tuple(groups) for groups in item_groups]
    fixed_indices_by_group: dict[str, tuple[int, ...]] = {}
    fixed_index_sets_by_group: dict[str, frozenset[int]] = {}
    mutable_fixed_indices: dict[str, list[int]] = {}
    for item_index, choices in enumerate(group_choices):
        if len(choices) == 1:
            mutable_fixed_indices.setdefault(choices[0], []).append(item_index)
    for order_group, indices in mutable_fixed_indices.items():
        fixed_indices_by_group[order_group] = tuple(indices)
        fixed_index_sets_by_group[order_group] = frozenset(indices)
    minimum_gross_by_group: list[dict[str, int]] = []
    tax_codes_by_order_group: dict[str, set[str]] = {}
    merchandise_bound_safe = True
    for item_index, groups in enumerate(item_groups):
        check_deadline("merchant search setup")
        group_minimums: dict[str, int] = {}
        for order_group, values in groups.items():
            check_deadline("merchant search setup")
            gross_values = [
                candidate_state(item_index, candidate).gross_cents
                for candidate in values
            ]
            group_minimums[order_group] = min(gross_values)
            scenario = scenario_by_order_group.get(order_group, {})
            tax_codes = {
                candidate_state(item_index, candidate).tax_code
                for candidate in values
            }
            tax_codes_by_order_group.setdefault(order_group, set()).update(tax_codes)
            membership_mode = str(scenario.get("membership", {}).get("mode", "sunk")).casefold()
            tax_rounding = str(scenario.get("tax", {}).get("rounding", "aggregate")).casefold()
            if (
                membership_mode not in {"sunk", "none"}
                or tax_rounding != "aggregate"
                or _monotone_tail_cutoff(scenario, tax_codes) is None
            ):
                merchandise_bound_safe = False
        minimum_gross_by_group.append(group_minimums)
    for order_group, tax_codes in tax_codes_by_order_group.items():
        if _monotone_tail_cutoff(
            scenario_by_order_group.get(order_group, {}), tax_codes,
        ) is None:
            merchandise_bound_safe = False
    if not merchandise_bound_safe and merchant_assignment_count > max_merchant_assignments:
        raise PlannerBudgetExceeded(
            f"{merchant_assignment_count} merchant assignments exceeds the exact search limit of "
            f"{max_merchant_assignments}."
        )

    merchant_search_nodes = 0
    evaluated_merchant_assignments = 0
    pruned_merchant_assignments = 0
    relaxed_assignment_pruned_count = 0
    relaxed_subtree_pruned_assignment_count = 0
    remaining_goods_subtree_pruned_assignment_count = 0
    def relaxed_order_lower_scores(
        order_group: str,
        minimum_goods_cents: int,
    ) -> tuple[tuple[int, int], ...] | None:
        cache_key = (order_group, minimum_goods_cents)
        cached = relaxed_order_lower_bound_cache.get(cache_key)
        if cached is not None:
            return cached
        tax_codes = tax_codes_by_order_group.get(order_group, set())
        scenario = scenario_by_order_group.get(order_group, {})
        tail_cutoff = _monotone_tail_cutoff(scenario, tax_codes)
        if tail_cutoff is None or len(tax_codes) != 1:
            return None
        starts = _fixed_fee_region_starts(scenario)
        if starts is None:
            return None
        candidate_amounts = {minimum_goods_cents}
        candidate_amounts.update(
            start for start in starts if start >= minimum_goods_cents
        )
        tax_code = next(iter(tax_codes))
        scored_amounts = [
            (amount, cached_state_score(order_group, ((tax_code, amount),)))
            for amount in sorted(candidate_amounts)
        ]
        # Within each fixed-fee region f(x) grows by at least the added goods
        # x. Therefore 100*f(x)-weight*x has its minimum at the region's first
        # allowed cent for every weight <= 100, including aggregate tax
        # rounding. The two score minima may use different witnesses; they
        # remain valid independent component-wise lower bounds.
        result = tuple(
            (
                min(100 * score[0] - weight * amount for amount, score in scored_amounts),
                min(100 * score[1] - weight * amount for amount, score in scored_amounts),
            )
            for weight in merchant_bound_weights
        )
        reserve_persistent_capacity(additional_states=1)
        relaxed_order_lower_bound_cache[cache_key] = result
        record_live_peak()
        return result

    def relaxed_order_lower_score(
        order_group: str,
        minimum_goods_cents: int,
    ) -> tuple[int, int] | None:
        scores = relaxed_order_lower_scores(order_group, minimum_goods_cents)
        return (scores[0][0] // 100, scores[0][1] // 100) if scores is not None else None

    def consider_assignment(selected_groups: tuple[str, ...], ordinal: int) -> None:
        nonlocal evaluated_merchant_assignments, pruned_merchant_assignments
        nonlocal relaxed_assignment_pruned_count
        check_deadline("merchant plan quotes")
        indices_by_group: dict[str, list[int]] = {}
        for index, order_group in enumerate(selected_groups):
            indices_by_group.setdefault(order_group, []).append(index)
        if len(ranked_heap) >= max_plans:
            lower_scores = []
            for order_group, raw_indices in sorted(indices_by_group.items()):
                minimum_goods = sum(
                    minimum_gross_by_group[index][order_group]
                    for index in raw_indices
                )
                lower_score = relaxed_order_lower_score(order_group, minimum_goods)
                if lower_score is None:
                    break
                lower_scores.append(lower_score)
            else:
                lower_rank = (
                    sum(score[0] for score in lower_scores),
                    sum(score[1] for score in lower_scores),
                    ordinal,
                )
                worst_rank = (-ranked_heap[0][0], -ranked_heap[0][1], -ranked_heap[0][2])
                if lower_rank >= worst_rank:
                    pruned_merchant_assignments += 1
                    relaxed_assignment_pruned_count += 1
                    return
        evaluated_merchant_assignments += 1
        order_witnesses: list[_ExactOrderWitness] = []
        for order_group, raw_indices in sorted(indices_by_group.items()):
            check_deadline("merchant plan quotes")
            order_witnesses.append(best_order(order_group, tuple(raw_indices)))
        charged_cents = sum(witness.score[1] for witness in order_witnesses)
        expected_net_cents = sum(witness.score[0] for witness in order_witnesses)
        rank_key = (expected_net_cents, charged_cents, ordinal)
        if len(ranked_heap) >= max_plans:
            worst_key = (-ranked_heap[0][0], -ranked_heap[0][1], -ranked_heap[0][2])
            if rank_key >= worst_key:
                return
        candidate_plan = {
            "id": f"exact_{ordinal:0{assignment_id_width}d}",
            "ordinal": ordinal,
            "order_witnesses": order_witnesses,
            "charged_cents": charged_cents,
            "expected_net_cents": expected_net_cents,
        }
        heap_entry = (-expected_net_cents, -charged_cents, -ordinal, candidate_plan)
        if len(ranked_heap) < max_plans:
            heappush(ranked_heap, heap_entry)
        else:
            heapreplace(ranked_heap, heap_entry)

    if merchandise_bound_safe:
        radices = [len(choices) for choices in group_choices]
        place_values = [1] * len(radices)
        for index in range(len(radices) - 2, -1, -1):
            place_values[index] = place_values[index + 1] * radices[index + 1]
        selected_groups: list[str | None] = [None] * len(group_choices)
        fixed_goods = 0
        selected_minimum_goods_by_group: dict[str, int] = {}
        variable_items = []
        for item_index, choices in enumerate(group_choices):
            if len(choices) == 1:
                selected_groups[item_index] = choices[0]
                minimum_gross = minimum_gross_by_group[item_index][choices[0]]
                fixed_goods += minimum_gross
                selected_minimum_goods_by_group[choices[0]] = (
                    selected_minimum_goods_by_group.get(choices[0], 0)
                    + minimum_gross
                )
                continue
            prices = [minimum_gross_by_group[item_index][group] for group in choices]
            variable_items.append((item_index, len(choices), max(prices) - min(prices)))
        # Explore high-impact price choices first so the fee-aware subtree
        # bound tightens early; use radix only as a secondary signal.
        # ``ordinal_offset`` still encodes the original Cartesian order, so
        # this changes traversal cost only, never result ordering.
        variable_items.sort(key=lambda row: (-row[2], -row[1], row[0]))
        search_items = [row[0] for row in variable_items]
        suffix_minimum_goods = [0] * (len(search_items) + 1)
        subtree_leaf_counts = [1] * (len(search_items) + 1)
        for depth in range(len(search_items) - 1, -1, -1):
            item_index = search_items[depth]
            suffix_minimum_goods[depth] = (
                suffix_minimum_goods[depth + 1]
                + min(minimum_gross_by_group[item_index].values())
            )
            subtree_leaf_counts[depth] = subtree_leaf_counts[depth + 1] * len(group_choices[item_index])

        selected_lower_scores_by_group: dict[str, tuple[tuple[int, int], ...]] = {}
        initial_relaxed_expected = [0] * len(merchant_bound_weights)
        initial_relaxed_charged = [0] * len(merchant_bound_weights)
        for order_group, minimum_goods in selected_minimum_goods_by_group.items():
            lower_scores = relaxed_order_lower_scores(order_group, minimum_goods)
            if lower_scores is None:
                raise RuntimeError("exact planner lost its proven merchant lower bound")
            selected_lower_scores_by_group[order_group] = lower_scores
            for index, lower_score in enumerate(lower_scores):
                initial_relaxed_expected[index] += lower_score[0]
                initial_relaxed_charged[index] += lower_score[1]

        def search_assignments(
            depth: int,
            goods_cents: int,
            ordinal_offset: int,
            relaxed_expected_scores: Sequence[int],
            relaxed_charged_scores: Sequence[int],
        ) -> None:
            nonlocal merchant_search_nodes, pruned_merchant_assignments
            nonlocal relaxed_subtree_pruned_assignment_count
            nonlocal remaining_goods_subtree_pruned_assignment_count
            check_deadline("merchant branch search")
            merchant_search_nodes += 1
            if merchant_search_nodes > max_merchant_search_nodes:
                raise PlannerBudgetExceeded(
                    f"Exact search exceeded {max_merchant_search_nodes} merchant nodes."
                )
            if len(ranked_heap) >= max_plans:
                lower_goods = goods_cents + suffix_minimum_goods[depth]
                lower_rank = (lower_goods, lower_goods, ordinal_offset + 1)
                worst_rank = (-ranked_heap[0][0], -ranked_heap[0][1], -ranked_heap[0][2])
                if lower_rank >= worst_rank:
                    pruned_merchant_assignments += subtree_leaf_counts[depth]
                    return
                if depth < len(search_items):
                    # For every completion with merchandise X >= lower_goods,
                    # 100*cost >= weight*lower_goods + sum(open-order minima).
                    # Unopened orders may be omitted because eligible quotes
                    # have nonnegative fees/taxes and cost at least X.  Taking
                    # each component's strongest bound preserves exact ranks.
                    relaxed_lower_rank = (
                        max(
                            (score + weight * lower_goods + 99) // 100
                            for score, weight in zip(relaxed_expected_scores, merchant_bound_weights)
                        ),
                        max(
                            (score + weight * lower_goods + 99) // 100
                            for score, weight in zip(relaxed_charged_scores, merchant_bound_weights)
                        ),
                        ordinal_offset + 1,
                    )
                    if relaxed_lower_rank >= worst_rank:
                        pruned_leaves = subtree_leaf_counts[depth]
                        pruned_merchant_assignments += pruned_leaves
                        relaxed_subtree_pruned_assignment_count += pruned_leaves
                        independent_order_rank = (
                            relaxed_expected_scores[0] // 100,
                            relaxed_charged_scores[0] // 100,
                            ordinal_offset + 1,
                        )
                        if independent_order_rank < worst_rank:
                            remaining_goods_subtree_pruned_assignment_count += pruned_leaves
                        return
            if depth == len(search_items):
                complete_groups = tuple(str(group) for group in selected_groups)
                consider_assignment(complete_groups, ordinal_offset + 1)
                return
            item_index = search_items[depth]
            choices = group_choices[item_index]
            ordered_choices = sorted(
                enumerate(choices),
                key=lambda row: (minimum_gross_by_group[item_index][row[1]], row[0]),
            )
            for choice_index, order_group in ordered_choices:
                check_deadline("merchant branch search")
                selected_groups[item_index] = order_group
                prior_group_present = order_group in selected_minimum_goods_by_group
                prior_group_goods = selected_minimum_goods_by_group.get(order_group, 0)
                next_group_goods = prior_group_goods + minimum_gross_by_group[item_index][order_group]
                selected_minimum_goods_by_group[order_group] = next_group_goods
                prior_lower_scores = selected_lower_scores_by_group.get(
                    order_group, ((0, 0),) * len(merchant_bound_weights),
                )
                next_lower_scores = relaxed_order_lower_scores(order_group, next_group_goods)
                if next_lower_scores is None:
                    raise RuntimeError("exact planner lost its proven merchant lower bound")
                selected_lower_scores_by_group[order_group] = next_lower_scores
                search_assignments(
                    depth + 1,
                    goods_cents + minimum_gross_by_group[item_index][order_group],
                    ordinal_offset + choice_index * place_values[item_index],
                    [score - prior[0] + next_score[0] for score, prior, next_score in zip(
                        relaxed_expected_scores, prior_lower_scores, next_lower_scores,
                    )],
                    [score - prior[1] + next_score[1] for score, prior, next_score in zip(
                        relaxed_charged_scores, prior_lower_scores, next_lower_scores,
                    )],
                )
                if prior_group_present:
                    selected_minimum_goods_by_group[order_group] = prior_group_goods
                    selected_lower_scores_by_group[order_group] = prior_lower_scores
                else:
                    selected_minimum_goods_by_group.pop(order_group, None)
                    selected_lower_scores_by_group.pop(order_group, None)
            selected_groups[item_index] = None

        search_assignments(
            0,
            fixed_goods,
            0,
            initial_relaxed_expected,
            initial_relaxed_charged,
        )
        merchant_search_mode = "proven_merchandise_branch_bound"
    else:
        for ordinal, selected_groups in enumerate(product(*group_choices), 1):
            check_deadline("exhaustive merchant search")
            merchant_search_nodes += 1
            if merchant_search_nodes > max_merchant_search_nodes:
                raise PlannerBudgetExceeded(
                    f"Exact search exceeded {max_merchant_search_nodes} merchant nodes."
                )
            consider_assignment(selected_groups, ordinal)
        merchant_search_mode = "streaming_exhaustive"

    if evaluated_merchant_assignments + pruned_merchant_assignments != merchant_assignment_count:
        raise RuntimeError("exact planner merchant search accounting mismatch")

    selected_plans = sorted(
        (entry[3] for entry in ranked_heap),
        key=lambda plan: (plan["expected_net_cents"], plan["charged_cents"], plan["ordinal"]),
    )
    for source in selected_plans:
        quoted_orders: list[tuple[dict[str, Any], Any]] = []
        assignment_rows: list[dict[str, Any]] = []
        selected_candidate_pairs: list[tuple[int, _Candidate]] = []
        for witness in source["order_witnesses"]:
            order, assignments, quote, selected_pairs = materialize_order(witness)
            quoted_orders.append((order, quote))
            assignment_rows.extend(assignments)
            selected_candidate_pairs.extend(selected_pairs)
        if (
            sum(quote.expected_net_cents for _, quote in quoted_orders) != source["expected_net_cents"]
            or sum(quote.charged_cents for _, quote in quoted_orders) != source["charged_cents"]
        ):
            raise RuntimeError("exact planner plan-score mismatch; refused to claim an optimum")
        source["quoted_orders"] = quoted_orders
        source["assignments"] = assignment_rows
        source["selected_candidate_pairs"] = selected_candidate_pairs
        source["store_labels"] = sorted({row["merchant"] for row in assignment_rows})
        source["stores"] = sorted({row["merchant_id"] for row in assignment_rows})
        source["label"] = (
            f"Single order from {source['store_labels'][0]}"
            if len(source["store_labels"]) == 1
            else "Split order from " + " + ".join(source["store_labels"])
        )

    audit = {
        "raw_candidate_counts": raw_candidate_counts,
        "merchant_assignment_count": merchant_assignment_count,
        "combination_count": merchant_assignment_count,
        "merchant_search_mode": merchant_search_mode,
        "merchant_search_nodes": merchant_search_nodes,
        "evaluated_merchant_assignments": evaluated_merchant_assignments,
        "pruned_merchant_assignments": pruned_merchant_assignments,
        "dp_state_count": dp_state_count,
        "dp_transition_count": dp_transition_count,
        "dp_work_unit_count": dp_work_unit_count,
        "dp_peak_live_state_count": dp_peak_live_state_count,
        "dp_peak_live_bit_count": dp_peak_live_bit_count,
        "bitset_order_count": bitset_order_count,
        "bitset_fallback_order_count": bitset_fallback_order_count,
        "mapping_order_count": mapping_order_count,
        "quote_state_cache_count": len(score_cache),
        "order_quote_cache_count": len(materialized_order_cache),
        "order_witness_cache_count": len(order_witness_cache),
        "cached_frontier_count": len(bitset_subset_cache),
        "cached_frontier_state_count": cached_frontier_state_count,
        "cached_frontier_bit_count": cached_frontier_bit_count,
        "cached_frontier_eviction_count": cached_frontier_eviction_count,
        "relaxed_order_lower_bound_cache_count": len(relaxed_order_lower_bound_cache),
        "persistent_dp_state_count": (
            cached_frontier_state_count
            + len(order_witness_cache)
            + len(score_cache)
            + len(relaxed_order_lower_bound_cache)
        ),
        "relaxed_assignment_pruned_count": relaxed_assignment_pruned_count,
        "relaxed_subtree_pruned_assignment_count": relaxed_subtree_pruned_assignment_count,
        "remaining_goods_subtree_pruned_assignment_count": remaining_goods_subtree_pruned_assignment_count,
        "merchant_bound_multipliers_percent": list(merchant_bound_weights),
        "tail_dominated_transition_count": tail_dominated_transition_count,
        "monotone_tail_cutoffs": dict(sorted(monotone_tail_cutoffs.items())),
        "monotone_tail_eligible_order_count": monotone_tail_eligible_order_count,
        "full_state_order_count": full_state_order_count,
        "optimality_proven": True,
        "optimality_scope": (
            "exact_for_displayed_snapshot_current_prices; promotions_not_modeled; "
            "catch-weight estimates remain uncertain"
            if promotion_not_modeled
            else "exact_for_supplied_snapshot_values; catch-weight estimates remain uncertain"
        ),
        "displayed_price_optimality_proven": True,
        "displayed_price_optimality_scope": "exact_for_displayed_snapshot_current_prices",
        "payment_optimality_proven": not promotion_not_modeled,
        "payment_optimality_scope": (
            _PROMOTION_PAYMENT_SCOPE
            if promotion_not_modeled
            else "exact_for_supplied_snapshot_values_under_supplied_payment_scenarios"
        ),
        "pruning_basis": "+".join([
            "identical_quote_state",
            *(
                ["proven_monotone_tail_dominance"]
                if tail_dominated_transition_count
                else []
            ),
            *(
                ["proven_relaxed_fixed_fee_internal_subtree_bound"]
                if relaxed_subtree_pruned_assignment_count
                else []
            ),
            *(
                ["proven_remaining_goods_fixed_fee_lagrangian_bound"]
                if remaining_goods_subtree_pruned_assignment_count
                else []
            ),
        ]),
    }
    global_warnings = list(dict.fromkeys(warning_set))
    ranked: list[dict[str, Any]] = []
    for source in selected_plans:
        check_deadline("assembling results")
        order_rows = []
        plan_warnings = []
        cashback_cents = 0
        membership_cents = 0
        membership_paid_now_cents = 0
        for index, (order, quote) in enumerate(source["quoted_orders"], 1):
            order_label = order.get("label", order.get("id", f"order_{index}"))
            plan_warnings.extend(str(value) for value in order.get("warnings", ()) if value)
            plan_warnings.extend(f"{order_label}: {warning}" for warning in quote.warnings)
            cashback_cents += quote.cashback_cents
            if quote.membership_paid_now:
                membership_paid_now_cents += quote.membership_cents
            else:
                membership_cents += quote.membership_cents
            order_rows.append({
                "id": order.get("id", f"order_{index}"),
                "label": order_label,
                "quote": quote.as_dict(),
            })
        selected_candidate_keys = {
            _candidate_comparison_identity(
                canonical_id=item_list[item_index].canonical_id,
                merchant_id=candidate.merchant_id,
                order_group=candidate.order_group,
                offer_id=candidate.offer_id,
                unit_price=f"{candidate.unit_price.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}",
                source_ref=candidate.raw.get("source_ref"),
                raw_evidence=candidate.raw,
            )
            for item_index, candidate in source["selected_candidate_pairs"]
        }
        candidate_comparison = []
        for identity, comparison_row in candidate_comparison_rows:
            row = dict(comparison_row)
            row["selected"] = identity in selected_candidate_keys
            candidate_comparison.append(row)
        result = {
            "id": source["id"],
            "label": source["label"],
            "order_count": len(order_rows),
            "charged_today": cents_to_dollars(source["charged_cents"]),
            "cashback": cents_to_dollars(cashback_cents),
            "membership_allocation": cents_to_dollars(membership_cents),
            "membership_paid_now": cents_to_dollars(membership_paid_now_cents),
            "expected_net": cents_to_dollars(source["expected_net_cents"]),
            "plan_ledger": [],
            "warnings": list(dict.fromkeys([*plan_warnings, *global_warnings])),
            "orders": order_rows,
            "assignments": source["assignments"],
            "stores": source["stores"],
            "store_labels": source["store_labels"],
            "candidate_comparison": candidate_comparison,
        }
        result.update(audit)
        result.update(_additional_spend_result_fields(
            additional_spend, additional_spend_audit, source["assignments"],
        ))
        ranked.append(result)
    return ranked


# A descriptive alias for callers that prefer a verb matching the CLI command.
generate_basket_plans = plan_basket


__all__ = ["PlannerBudgetExceeded", "generate_basket_plans", "plan_basket", "plan_basket_exact"]
