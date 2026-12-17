"""Convert DoorDash JSONL exports to editable, explicitly matched offers."""

from __future__ import annotations

import json
import re
from typing import Iterable

from .units import parse_decimal, canonical_unit, MASS_TO_G, VOLUME_TO_ML, COUNT_UNITS


def read_exports(lines: Iterable[str]) -> list[dict]:
    """Keep a narrow projection and separate distinct stores, even for reused IDs."""
    result = []
    seen = set()
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or row.get("schema_version") != 1 or row.get("platform") != "doordash":
            raise ValueError(f"Expected a DoorDash schema 1 object on line {n}")
        store = str(row.get("store_id") or "")
        product = str(row.get("external_id") or "")
        name = row.get("name")
        if not re.fullmatch(r"[0-9]{1,18}", store) or not re.fullmatch(r"[a-zA-Z0-9:_-]{1,128}", product):
            raise ValueError(f"Invalid store or product ID on line {n}")
        if not isinstance(name, str) or not name.strip() or len(name) > 256:
            raise ValueError(f"Invalid product name on line {n}")
        key = f"store_{store}:{product}"
        if key in seen:
            raise ValueError(f"Repeated product on line {n}. Use one observation per store and product.")
        seen.add(key)
        price = parse_decimal(row.get("price"))
        if price <= 0 or price > 1_000_000:
            raise ValueError(f"Invalid amount on line {n}")
        candidate = {
            "canonical_id": key, "offer_id": key, "description": name.strip(),
            "merchant_id": f"store_{store}", "merchant": f"Store {store}",
            "platform": "doordash", "unit_price": str(price),
            "match_status": "manual_review",
            "sold_out": bool(row.get("sold_out")),
            "quarantine": bool(row.get("low_confidence") or row.get("quarantine")),
            "external_id_synthetic": bool(row.get("external_id_synthetic")),
        }
        package = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([a-zA-Z ]+)", str(row.get("unit") or ""))
        if package:
            value = parse_decimal(package[1])
            unit = canonical_unit(package[2])
            if 0 < value <= 1_000_000 and (unit in MASS_TO_G or unit in VOLUME_TO_ML or unit in COUNT_UNITS):
                candidate.update(package_value=float(value), package_unit=unit,
                                 package_value_estimated=bool(row.get("package_value_estimated")))
        # A per-weight rate cannot serve as a package price on its own.
        if row.get("current_unit") and row["current_unit"] not in ("each", "pack"):
            candidate["listed_unit"] = str(row["current_unit"])
            candidate["listed_unit_price"] = str(price)
            candidate.pop("unit_price")
            if row.get("estimated_total_price") is not None:
                total = parse_decimal(row["estimated_total_price"])
                if not 0 < total <= 1_000_000:
                    raise ValueError(f"Invalid package total on line {n}")
                candidate.update(unit_price=str(total), estimated_total_price=str(total),
                                 price_semantics="estimated_catch_weight_total")
        for field in ("original_price", "promo_text"):
            if row.get(field):
                candidate["promotion_evidence"] = True
        result.append(candidate)
    if not result:
        raise ValueError("No products found")
    return result
