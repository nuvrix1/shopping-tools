"""Validated customer-entered product subtotals for shops outside the catalog."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
from typing import Any, Mapping


MAX_ADDITIONAL_SPEND = Decimal("10000.00")
_NUMERIC_AMOUNT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")


def normalize_additional_spend(value: Any) -> dict[str, str]:
    """Return positive cent-precise amounts in stable shop order.

    Omitted input and zero amounts mean no additional purchases. Invalid
    amounts fail explicitly so a mandatory purchase cannot silently disappear.
    """

    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("additional_spend must be an object mapping shops to amounts")
    if any(not isinstance(shop, str) or not re.fullmatch(r"[a-z0-9_]{1,128}", shop) for shop in value):
        raise ValueError("Use lowercase merchant IDs with digits and underscores")
    result: dict[str, str] = {}
    for shop in sorted(value):
        raw = value[shop]
        error = (
            f"additional_spend.{shop} must be a finite nonnegative amount "
            "with at most 2 decimal places, up to 10000.00"
        )
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float, Decimal)):
            raise ValueError(error)
        if isinstance(raw, str) and len(raw) > 64:
            raise ValueError(error)
        if isinstance(raw, int) and (raw < 0 or raw > 10000):
            raise ValueError(error)
        amount_text = str(raw).strip()
        if len(amount_text) > 64 or not _NUMERIC_AMOUNT.fullmatch(amount_text):
            raise ValueError(error)
        try:
            amount = Decimal(amount_text)
        except InvalidOperation:
            raise ValueError(error) from None
        if (
            not amount.is_finite()
            or amount < 0
            or amount > MAX_ADDITIONAL_SPEND
            or amount.as_tuple().exponent < -2
        ):
            raise ValueError(error)
        if amount > 0:
            result[shop] = f"{amount:.2f}"
    return result


__all__ = ["MAX_ADDITIONAL_SPEND", "normalize_additional_spend"]
