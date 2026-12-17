"""Composable, cent-accurate basket quotation engine.

The engine is intentionally independent of either marketplace.  A parsed offer
is converted to a basket line, and a scenario supplies membership, promotion,
tax, fee, tip and cashback rules.  Every calculation is returned as a ledger so
that a receipt can be reconciled without rewriting the offer data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Mapping

from .units import cents_to_dollars, parse_decimal


CENT = Decimal("0.01")


def _money(value: Any) -> Decimal:
    return parse_decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _round_cents(value: Decimal) -> int:
    return int(value.quantize(CENT, rounding=ROUND_HALF_UP) * 100)


def _date(value: Any) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _active(rule: Mapping[str, Any], context: Mapping[str, Any], basis: Decimal) -> bool:
    """Evaluate the common membership, coupon, date and threshold guards."""

    if rule.get("enabled", True) is False:
        return False
    memberships = {str(item).casefold() for item in context.get("memberships", ())}
    coupons = {str(item).casefold() for item in context.get("coupons", ())}
    required = rule.get("requires_membership")
    if required and str(required).casefold() not in memberships:
        return False
    required_coupon = rule.get("requires_coupon")
    if required_coupon and str(required_coupon).casefold() not in coupons:
        return False
    on = context.get("on")
    if on is not None:
        today = _date(on)
        if rule.get("valid_from") and today < _date(rule["valid_from"]):
            return False
        if rule.get("valid_until") and today > _date(rule["valid_until"]):
            return False
        weekdays = rule.get("days_of_week")
        if weekdays:
            names = {str(item).casefold() for item in weekdays}
            if today.strftime("%A").casefold() not in names and str(today.weekday()) not in names:
                return False
    minimum = rule.get("minimum_basis", rule.get("min_subtotal"))
    if minimum is not None and basis < _money(minimum):
        return False
    maximum = rule.get("maximum_basis", rule.get("max_subtotal"))
    if maximum is not None and basis > _money(maximum):
        return False
    return True


def _cap(value: Decimal, rule: Mapping[str, Any]) -> Decimal:
    floor = rule.get("minimum_amount", rule.get("floor"))
    if floor is not None:
        value = max(value, _money(floor))
    cap = rule.get("maximum_amount", rule.get("cap"))
    if cap is not None:
        value = min(value, _money(cap))
    return value


def _rule_amount(rule: Mapping[str, Any], basis: Decimal, quantity: Decimal = Decimal("1")) -> Decimal:
    kind = str(rule.get("kind", rule.get("type", "fixed"))).casefold()
    if kind in {"percent", "percentage", "discount_percent", "cashback_percent"}:
        amount = basis * parse_decimal(rule.get("rate", rule.get("percent", 0)))
        # Rates may be written as 15 or 0.15.  The explicit percent flag keeps
        # JSON readable for non-programmers.
        if rule.get("rate_is_percent") or parse_decimal(rule.get("rate", rule.get("percent", 0))) > 1:
            amount = amount / 100
    elif kind in {"fixed", "fixed_amount", "discount_fixed", "cashback_fixed"}:
        amount = _money(rule.get("amount", 0))
    elif kind in {"per_unit", "fixed_per_unit"}:
        amount = _money(rule.get("amount", 0)) * quantity
    elif kind in {"threshold_fixed", "minimum_spend_credit"}:
        amount = _money(rule.get("amount", 0)) if basis >= _money(rule.get("threshold", rule.get("minimum_basis", 0))) else Decimal("0")
    else:
        raise ValueError(f"unsupported rule kind: {kind}")
    return _cap(max(amount, Decimal("0")), rule)


def _line_discount(line: Mapping[str, Any], quantity: Decimal, context: Mapping[str, Any], gross: Decimal) -> tuple[Decimal, list[str]]:
    discount = Decimal("0")
    applied: list[str] = []
    for index, rule in enumerate(line.get("discounts", ())):
        if not _active(rule, context, gross - discount):
            continue
        before = discount
        kind = str(rule.get("kind", rule.get("type", "percent"))).casefold()
        if kind in {"buy_x_get_y_percent", "buy_x_get_y"}:
            buy_value = parse_decimal(rule.get("buy", rule.get("x", 1)))
            get_value = parse_decimal(rule.get("get", rule.get("y", 1)))
            if buy_value != buy_value.to_integral_value() or buy_value < 1:
                raise ValueError("buy_x_get_y buy must be a positive integer")
            if get_value != get_value.to_integral_value() or get_value < 1:
                raise ValueError("buy_x_get_y get must be a positive integer")
            if quantity != quantity.to_integral_value():
                raise ValueError("buy_x_get_y requires an integer line quantity")
            buy = int(buy_value)
            get = int(get_value)
            rate = parse_decimal(rule.get("discount_rate", rule.get("get_discount", 1)))
            if rate > 1 or rule.get("rate_is_percent"):
                rate /= 100
            if not Decimal("0") <= rate <= Decimal("1"):
                raise ValueError("buy_x_get_y discount rate must be between 0 and 1")
            group = buy + get
            groups = int(quantity // group) if group else 0
            discounted_units = groups * get
            discount += _money(line.get("unit_price", 0)) * rate * discounted_units
        elif kind in {"buy_n_for", "price_for_n"}:
            n_value = parse_decimal(rule.get("n", rule.get("quantity", 1)))
            if n_value != n_value.to_integral_value() or n_value < 1:
                raise ValueError("buy_n_for n must be a positive integer")
            if quantity != quantity.to_integral_value():
                raise ValueError("buy_n_for requires an integer line quantity")
            n = int(n_value)
            bundle = _money(rule.get("bundle_price", rule.get("amount", 0)))
            if bundle < 0:
                raise ValueError("buy_n_for bundle_price cannot be negative")
            bundles = int(quantity // n) if n else 0
            remainder = quantity - Decimal(bundles * n)
            target = bundle * bundles + _money(line.get("unit_price", 0)) * remainder
            discount += max(Decimal("0"), gross - discount - target)
        else:
            discount += _rule_amount(rule, gross - discount, quantity)
        if discount > before:
            applied.append(str(rule.get("id", f"line_discount_{index + 1}")))
    return max(Decimal("0"), min(discount, gross)), applied


def _allocate_cents(total: int, weights: list[Decimal]) -> list[int]:
    """Allocate cents proportionally with a deterministic largest remainder."""

    if not weights:
        return []
    if total == 0 or sum(weights) <= 0:
        result = [0] * len(weights)
        if result:
            result[0] = total
        return result
    total_weight = sum(weights)
    raw = [Decimal(total) * weight / total_weight for weight in weights]
    floors = [int(value // 1) for value in raw]
    remainder = total - sum(floors)
    order = sorted(range(len(raw)), key=lambda i: (raw[i] - floors[i], -i), reverse=True)
    for i in order[:remainder]:
        floors[i] += 1
    return floors


@dataclass
class LineQuote:
    id: str
    description: str
    quantity: str
    gross_cents: int
    discount_cents: int
    net_cents: int
    taxable_cents: int
    tax_code: str
    applied_discounts: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "description": self.description,
            "quantity": self.quantity,
            "gross": cents_to_dollars(self.gross_cents),
            "line_discounts": cents_to_dollars(self.discount_cents),
            "net": cents_to_dollars(self.net_cents),
            "taxable": cents_to_dollars(self.taxable_cents),
            "tax_code": self.tax_code,
            "applied_discounts": self.applied_discounts,
        }


@dataclass
class LedgerEntry:
    stage: str
    id: str
    label: str
    cents: int
    basis: str | None = None
    rule: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "id": self.id,
            "label": self.label,
            "amount": cents_to_dollars(self.cents),
            "basis": self.basis,
            "rule": self.rule,
        }


@dataclass
class BasketQuote:
    lines: list[LineQuote]
    ledger: list[LedgerEntry]
    merchandise_cents: int
    discounted_merchandise_cents: int
    charged_cents: int
    cashback_cents: int
    membership_cents: int
    membership_mode: str
    membership_paid_now: bool
    expected_net_cents: int
    warnings: list[str] = field(default_factory=list)
    calibration: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "lines": [line.as_dict() for line in self.lines],
            "ledger": [entry.as_dict() for entry in self.ledger],
            "totals": {
                "merchandise": cents_to_dollars(self.merchandise_cents),
                "discounted_merchandise": cents_to_dollars(self.discounted_merchandise_cents),
                "charged_today": cents_to_dollars(self.charged_cents),
                "cashback": cents_to_dollars(self.cashback_cents),
                "membership_paid_now": cents_to_dollars(self.membership_cents if self.membership_paid_now else 0),
                "membership_allocation": cents_to_dollars(0 if self.membership_paid_now else self.membership_cents),
                "membership_treatment": self.membership_mode,
                "expected_net": cents_to_dollars(self.expected_net_cents),
            },
            "warnings": self.warnings,
            "calibration": self.calibration,
        }


def quote_basket(basket: Mapping[str, Any], scenario: Mapping[str, Any], on: str | date | None = None) -> BasketQuote:
    """Quote one order under a scenario.

    Basket line prices are explicit because a marketplace snapshot can contain
    several price observations (member, regular, variable-weight estimate).
    Select the observation in the matching/basket file before calling this
    function.
    """

    quote_date = _date(on or basket.get("as_of") or scenario.get("as_of") or date.today())
    context = {
        "memberships": scenario.get("memberships", []),
        "coupons": scenario.get("coupons", []),
        "on": quote_date,
    }
    supported_stages = {"order_discount", "discount", "fee", "cashback"}
    for rule in scenario.get("rules", ()):
        stage = str(rule.get("stage", "")).casefold()
        if stage not in supported_stages:
            raise ValueError(f"unsupported scenario rule stage: {stage or '<missing>'}")
    lines: list[LineQuote] = []
    warnings: list[str] = []
    if scenario.get("incomplete"):
        warnings.append("Incomplete scenario. Check taxes and fees before ordering.")
    calibration = scenario.get("calibration", {})
    if not isinstance(calibration, Mapping):
        calibration = {}
    if calibration.get("status") == "receipt_calibrated_estimate" and calibration.get("notice"):
        warnings.append(str(calibration["notice"]))
    for index, raw in enumerate(basket.get("lines", ())):
        line_id = str(raw.get("id", raw.get("offer_id", f"line_{index + 1}")))
        quantity = parse_decimal(raw.get("quantity", 1))
        if quantity < 0:
            raise ValueError(f"negative quantity for {line_id}")
        if "unit_price" not in raw:
            raise ValueError(f"missing unit_price for {line_id}")
        unit_price = _money(raw["unit_price"])
        if unit_price < 0:
            raise ValueError(f"negative unit_price for {line_id}")
        gross = unit_price * quantity
        discount, applied = _line_discount(raw, quantity, context, gross)
        net = max(Decimal("0"), gross - discount)
        tax_code = str(raw.get("tax_code", "grocery"))
        lines.append(LineQuote(
            id=line_id,
            description=str(raw.get("description", raw.get("name", line_id))),
            quantity=str(quantity),
            gross_cents=_round_cents(gross),
            discount_cents=_round_cents(discount),
            net_cents=_round_cents(net),
            taxable_cents=_round_cents(net),
            tax_code=tax_code,
            applied_discounts=applied,
        ))
    merchandise = sum(line.gross_cents for line in lines)
    line_discount = sum(line.discount_cents for line in lines)
    discounted_merchandise = merchandise - line_discount
    ledger: list[LedgerEntry] = []
    if line_discount:
        ledger.append(LedgerEntry("item_discount", "line_discounts", "Line discounts", -line_discount, "merchandise"))

    # Order-level discounts are applied after line promotions and before tax.
    order_discount = Decimal("0")
    order_discount_entries: list[LedgerEntry] = []
    order_rules = [rule for rule in scenario.get("rules", ()) if str(rule.get("stage", "")).casefold() in {"order_discount", "discount"}]
    order_basis = (Decimal(discounted_merchandise) / 100).quantize(CENT)
    for index, rule in enumerate(order_rules):
        basis_name = str(rule.get("basis", "discounted_merchandise"))
        basis_map = {
            "merchandise": Decimal(merchandise) / 100,
            "discounted_merchandise": order_basis,
        }
        if basis_name not in basis_map:
            raise ValueError(f"unsupported order discount basis: {basis_name}")
        rule_basis = basis_map[basis_name] - order_discount
        if not _active(rule, context, rule_basis):
            continue
        amount = min(
            _rule_amount(rule, rule_basis),
            max(Decimal("0"), rule_basis),
        )
        order_discount += amount
        entry = LedgerEntry("order_discount", str(rule.get("id", f"order_discount_{index + 1}")), str(rule.get("label", "Order discount")), -_round_cents(amount), basis_name, dict(rule))
        ledger.append(entry)
        order_discount_entries.append(entry)
    order_discount_cents = min(_round_cents(order_discount), discounted_merchandise)
    if order_discount_entries:
        recorded_cents = -sum(entry.cents for entry in order_discount_entries)
        order_discount_entries[-1].cents -= order_discount_cents - recorded_cents
    if order_discount_cents:
        weights = [Decimal(line.net_cents) for line in lines]
        allocations = _allocate_cents(order_discount_cents, weights)
        for line, allocation in zip(lines, allocations):
            line.taxable_cents = max(0, line.net_cents - allocation)
    else:
        for line in lines:
            line.taxable_cents = line.net_cents
    taxable_total = sum(line.taxable_cents for line in lines)

    # Item tax codes permit one scenario to handle taxable and non-taxable food.
    tax_cfg = scenario.get("tax", {})
    rates = tax_cfg.get("rates", {})
    default_rate = parse_decimal(tax_cfg.get("default_rate", 0))
    tax_rounding = str(tax_cfg.get("rounding", "aggregate")).casefold()
    if tax_rounding not in {"aggregate", "line"}:
        raise ValueError(f"unsupported tax rounding mode: {tax_rounding}")
    tax_cents = 0
    if tax_rounding == "line":
        for line in lines:
            rate = parse_decimal(rates.get(line.tax_code, default_rate))
            if rate < 0:
                raise ValueError(f"negative tax rate for {line.tax_code}")
            if rate > 1 or tax_cfg.get("rate_is_percent"):
                rate /= 100
            tax_cents += _round_cents(Decimal(line.taxable_cents) / 100 * rate)
    else:
        for code in sorted({line.tax_code for line in lines}):
            basis = sum(line.taxable_cents for line in lines if line.tax_code == code)
            rate = parse_decimal(rates.get(code, default_rate))
            if rate < 0:
                raise ValueError(f"negative tax rate for {code}")
            if rate > 1 or tax_cfg.get("rate_is_percent"):
                rate /= 100
            tax_cents += _round_cents(Decimal(basis) / 100 * rate)
    if tax_cents:
        ledger.append(LedgerEntry("tax", "sales_tax", str(tax_cfg.get("label", "Tax")), tax_cents, "taxable_merchandise", dict(tax_cfg)))

    # Fees are calculated against an explicit basis and can be conditional.
    fee_rules = [rule for rule in scenario.get("rules", ()) if str(rule.get("stage", "")).casefold() == "fee"]
    fee_cents = 0
    fee_tax_cents = 0
    pre_fee = (Decimal(taxable_total + tax_cents) / 100).quantize(CENT)
    for index, rule in enumerate(fee_rules):
        basis_name = str(rule.get("basis", "discounted_merchandise"))
        basis_map = {
            "merchandise": Decimal(merchandise) / 100,
            "discounted_merchandise": Decimal(taxable_total) / 100,
            "taxable_merchandise": Decimal(taxable_total) / 100,
            "pre_fee_total": pre_fee + Decimal(fee_cents) / 100,
        }
        if basis_name not in basis_map:
            raise ValueError(f"unsupported fee basis: {basis_name}")
        basis = basis_map[basis_name]
        if not _active(rule, context, basis):
            continue
        amount = _rule_amount(rule, basis)
        cents = _round_cents(amount)
        fee_cents += cents
        ledger.append(LedgerEntry("fee", str(rule.get("id", f"fee_{index + 1}")), str(rule.get("label", "Platform fee")), cents, basis_name, dict(rule)))
        fee_tax_code = rule.get("tax_code")
        if fee_tax_code is not None:
            fee_rate = parse_decimal(rates.get(fee_tax_code, default_rate))
            if fee_rate < 0:
                raise ValueError(f"negative tax rate for {fee_tax_code}")
            if fee_rate > 1 or tax_cfg.get("rate_is_percent"):
                fee_rate /= 100
            fee_tax_cents += _round_cents(Decimal(cents) / 100 * fee_rate)
    if fee_tax_cents:
        tax_cents += fee_tax_cents
        ledger.append(LedgerEntry("tax", "fee_tax", str(tax_cfg.get("fee_label", "Fee tax")), fee_tax_cents, "taxable_fees", dict(tax_cfg)))

    # Tip is deliberately separate from platform fees and can be zero.
    tip_cfg = scenario.get("tip")
    tip_cents = 0
    if tip_cfg:
        basis_name = str(tip_cfg.get("basis", "discounted_merchandise"))
        basis_map = {
            "merchandise": Decimal(merchandise) / 100,
            "discounted_merchandise": Decimal(taxable_total) / 100,
            "pre_tip_total": Decimal(taxable_total + tax_cents + fee_cents) / 100,
        }
        if basis_name not in basis_map:
            raise ValueError(f"unsupported tip basis: {basis_name}")
        basis = basis_map[basis_name]
        if _active(tip_cfg, context, basis):
            tip_cents = _round_cents(_rule_amount({**tip_cfg, "kind": tip_cfg.get("kind", "percent")}, basis))
            if tip_cents:
                ledger.append(LedgerEntry("tip", "tip", str(tip_cfg.get("label", "Tip")), tip_cents, basis_name, dict(tip_cfg)))

    charged = discounted_merchandise - order_discount_cents + tax_cents + fee_cents + tip_cents

    # Membership can be sunk, paid-now, or allocated over expected orders.
    membership_cfg = scenario.get("membership", {})
    membership_cents = 0
    membership_mode = str(membership_cfg.get("mode", "sunk")).casefold()
    membership_paid_now = False
    if membership_mode in {"paid_now", "allocate", "amortize"}:
        membership_amount = _money(membership_cfg.get("monthly_cost", membership_cfg.get("amount", 0)))
        if membership_amount < 0:
            raise ValueError("membership cost cannot be negative")
        if membership_mode in {"allocate", "amortize"}:
            orders = int(membership_cfg.get("expected_orders", 1))
            if orders < 1:
                raise ValueError("membership expected_orders must be at least 1")
            allocation_index = int(membership_cfg.get("allocation_index", 1))
            if not 1 <= allocation_index <= orders:
                raise ValueError("membership allocation_index must be within expected_orders")
            monthly_cents = _round_cents(membership_amount)
            base_cents, extra_orders = divmod(monthly_cents, orders)
            membership_cents = base_cents + (1 if allocation_index <= extra_orders else 0)
        else:
            membership_paid_now = True
            membership_cents = _round_cents(membership_amount)
        if membership_cents:
            label = "Membership renewal" if membership_paid_now else "Membership allocation"
            ledger.append(LedgerEntry("membership", "membership", label, membership_cents, None, dict(membership_cfg)))
    elif membership_mode not in {"sunk", "none"}:
        warnings.append(f"Unknown membership mode {membership_mode}")

    cashback_cents = 0
    cashback_rules = [rule for rule in scenario.get("rules", ()) if str(rule.get("stage", "")).casefold() == "cashback"]
    transaction_charged_cents = charged + (membership_cents if membership_paid_now else 0)
    cashback_basis_map = {
        "merchandise": Decimal(merchandise) / 100,
        "discounted_merchandise": Decimal(taxable_total) / 100,
        "charged_total": Decimal(transaction_charged_cents) / 100,
        "pre_cashback_total": Decimal(transaction_charged_cents) / 100,
    }
    for index, rule in enumerate(cashback_rules):
        basis_name = str(rule.get("basis", "charged_total"))
        if basis_name not in cashback_basis_map:
            raise ValueError(f"unsupported cashback basis: {basis_name}")
        basis = cashback_basis_map[basis_name]
        if not _active(rule, context, basis):
            continue
        amount = _rule_amount(rule, basis)
        requested_cents = _round_cents(amount)
        remaining_cents = max(0, transaction_charged_cents - cashback_cents)
        cents = min(requested_cents, remaining_cents)
        if cents < requested_cents:
            warnings.append(f"Cashback {rule.get('id', index + 1)} limited to the remaining charge")
        cashback_cents += cents
        ledger.append(LedgerEntry("cashback", str(rule.get("id", f"cashback_{index + 1}")), str(rule.get("label", "Cashback")), -cents, basis_name, dict(rule)))

    if membership_paid_now:
        charged = transaction_charged_cents
        expected_net = charged - cashback_cents
    else:
        expected_net = charged + membership_cents - cashback_cents
    return BasketQuote(
        lines=lines,
        ledger=ledger,
        merchandise_cents=merchandise,
        discounted_merchandise_cents=discounted_merchandise - order_discount_cents,
        charged_cents=charged,
        cashback_cents=cashback_cents,
        membership_cents=membership_cents,
        membership_mode=membership_mode,
        membership_paid_now=membership_paid_now,
        expected_net_cents=expected_net,
        warnings=warnings,
        calibration=dict(calibration),
    )


def compare_plans(plans: Iterable[Mapping[str, Any]], on: str | date | None = None) -> list[dict[str, Any]]:
    """Quote a small set of plans, where each plan may contain many orders.

    Fixed fees and tips are evaluated independently for every order.  This is
    why a split plan cannot be constructed by greedily picking the cheapest
    allocated item price.
    """

    result = []
    for plan in plans:
        raw_orders = plan.get("orders")
        if raw_orders is None:
            raw_orders = [{"basket": plan.get("basket", plan), "scenario": plan.get("scenario", {})}]
        raw_orders = list(raw_orders)
        candidate_dates = {
            str(value)
            for order in raw_orders
            for value in (
                order.get("basket", order).get("as_of"),
                order.get("scenario", {}).get("as_of"),
            )
            if value is not None
        }
        if on is not None:
            plan_date = _date(on)
        elif plan.get("as_of") is not None:
            plan_date = _date(plan["as_of"])
        elif len(candidate_dates) == 1:
            plan_date = _date(next(iter(candidate_dates)))
        elif len(candidate_dates) > 1:
            raise ValueError(f"plan {plan.get('id', 'plan')!r} has conflicting order dates; set plan.as_of")
        else:
            plan_date = date.today()
        orders = []
        charged_cents = 0
        expected_net_cents = 0
        cashback_cents = 0
        membership_cents = 0
        membership_paid_now_cents = 0
        plan_ledger: list[dict[str, Any]] = []
        plan_warnings: list[str] = []
        membership_group_counts: dict[str, int] = {}
        membership_paid_groups: set[str] = set()
        for index, order in enumerate(raw_orders):
            scenario = order.get("scenario", {})
            membership = scenario.get("membership", {})
            membership_mode = str(membership.get("mode", "sunk")).casefold()
            # A membership belongs to the account/plan, not to each merchant
            # order.  Use the explicit id when supplied, otherwise the shared
            # membership token before falling back to scenario
            # identity.  This prevents a split plan from charging or
            # allocating the same monthly membership twice.
            membership_tokens = tuple(sorted(str(value).casefold() for value in scenario.get("memberships", ()) if value))
            group = str(
                membership.get("id")
                or ("memberships:" + ",".join(membership_tokens) if membership_tokens else scenario.get("id") or repr(sorted(membership.items())))
            )
            if membership_mode in {"allocate", "amortize"} and "allocation_index" not in membership:
                membership_group_counts[group] = membership_group_counts.get(group, 0) + 1
                scenario = dict(scenario)
                scenario["membership"] = {**membership, "allocation_index": membership_group_counts[group]}
            elif membership_mode == "paid_now":
                if group in membership_paid_groups:
                    scenario = dict(scenario)
                    scenario["membership"] = {**membership, "mode": "sunk"}
                else:
                    membership_paid_groups.add(group)
            quote = quote_basket(order.get("basket", order), scenario, on=plan_date)
            order_label = order.get("label", order.get("id", f"order_{index + 1}"))
            plan_warnings.extend(f"{order_label}: {warning}" for warning in quote.warnings)
            charged_cents += quote.charged_cents
            expected_net_cents += quote.expected_net_cents
            cashback_cents += quote.cashback_cents
            if quote.membership_paid_now:
                membership_paid_now_cents += quote.membership_cents
            else:
                membership_cents += quote.membership_cents
            orders.append({
                "id": order.get("id", f"order_{index + 1}"),
                "label": order.get("label", order.get("id", f"order_{index + 1}")),
                "quote": quote.as_dict(),
            })
        plan_context = {
            "memberships": plan.get("memberships", []),
            "coupons": plan.get("coupons", []),
            "on": plan_date,
        }
        plan_cashback_cents = 0
        for index, rule in enumerate(plan.get("rules", ())):
            stage = str(rule.get("stage", "")).casefold()
            if stage not in {"cashback", "plan_cashback"}:
                raise ValueError(f"unsupported plan rule stage: {stage or '<missing>'}")
            basis_name = str(rule.get("basis", "charged_total"))
            basis_map = {
                "charged_total": Decimal(charged_cents) / 100,
                "pre_cashback_total": Decimal(max(0, charged_cents - cashback_cents)) / 100,
            }
            if basis_name not in basis_map:
                raise ValueError(f"unsupported plan cashback basis: {basis_name}")
            basis = basis_map[basis_name]
            if not _active(rule, plan_context, basis):
                continue
            requested_cents = _round_cents(_rule_amount(rule, basis))
            remaining_cents = max(0, charged_cents - cashback_cents - plan_cashback_cents)
            cents = min(requested_cents, remaining_cents)
            if cents < requested_cents:
                plan_warnings.append(f"Plan cashback {rule.get('id', index + 1)} limited to the remaining charge")
            plan_cashback_cents += cents
            plan_ledger.append(LedgerEntry(
                "plan_cashback",
                str(rule.get("id", f"plan_cashback_{index + 1}")),
                str(rule.get("label", "Plan cashback")),
                -cents,
                basis_name,
                dict(rule),
            ).as_dict())
        cashback_cents += plan_cashback_cents
        expected_net_cents -= plan_cashback_cents
        result.append({
            "id": plan.get("id", "plan"),
            "label": plan.get("label", plan.get("id", "plan")),
            "order_count": len(orders),
            "charged_today": cents_to_dollars(charged_cents),
            "cashback": cents_to_dollars(cashback_cents),
            "membership_allocation": cents_to_dollars(membership_cents),
            "membership_paid_now": cents_to_dollars(membership_paid_now_cents),
            "expected_net": cents_to_dollars(expected_net_cents),
            "plan_ledger": plan_ledger,
            "warnings": plan_warnings,
            "orders": orders,
        })
    return sorted(result, key=lambda item: (Decimal(item["expected_net"]), Decimal(item["charged_today"]), item["id"]))
