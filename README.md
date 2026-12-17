# Shopping tools

Use Python 3.11 or newer. Run these commands from the project directory. The Python tools use only the standard library. Installing with `python -m pip install .` also provides the `price-compare` command.

## Compare prices

Run `python -m price_compare.web` and open the printed loopback address. Enter offers or choose products from a DoorDash JSONL file. Confirm that equivalent offers use the same item name and quantity. The editor compares shelf prices and keeps the basket in the tab.

For tax, discounts, fees and cashback, run `python -m price_compare plan basket.json`. Supply JSON like this in a private file.

```json
{
  "basket": {"items": {"item": 2}},
  "candidates": {
    "item": [{"merchant": "first", "price": 3}, {"merchant": "second", "price": 2}]
  },
  "scenarios": {"second": {"rules": [{"stage": "fee", "amount": 1}]}}
}
```

Use a single currency with two decimal places. Use distinct merchant IDs. To cover a required amount, replace the item count with an object containing `demand_quantity` and `demand_unit`, and supply each offer's `package_value` and `package_unit`. The planner rounds up to whole packages.

| Command | Input |
| --- | --- |
| `plan` | Basket, candidates and optional scenarios. Exact search within budget for the modeled rules. Excludes line-specific discounts. |
| `bounded` | Same format. Includes line discounts and warns when the search is truncated. |
| `quote` | Object with a `basket` containing `lines` with `unit_price` and `quantity`, plus an optional `scenario`. |
| `compare` | Array of plans, each with an `id` and `orders` containing quote inputs. |

Pass `-` for standard input. Results are JSON. Review warnings and checkout totals. Library functions include `price_compare.demand.aggregate_needs`, `price_compare.inventory_planning.apply_inventory_to_items` with `price_compare.inventory.InventoryLedger`, and `price_compare.substitution.suggest_substitutions` with user-supplied alternatives.

## Browser tools

Use only authorized public pages. Keep exports private. Store IDs, timestamps and product selections can reveal location and shopping patterns. Page layouts may change. Check each export before use.

- Install `scripts/price_rounder.user.js` in a userscript manager for approximate display of recognized dollar prices on DoorDash. The script menu restores exact prices. Currency conversion is off by default. To convert a per-pound rate, specify a `conversion` object with a currency `code`, exchange multiplier `rate` and target mass in `grams`. Additional sites need matching host rules and verified product selectors.
- Install `scripts/doordash_price_collector.user.js` with DOM or JavaScript sandbox isolation. Open a store page with a numeric ID. **Export JSONL** downloads observed products. Scrolling can load more cards. Collection may be incomplete.
- Run `scripts/doordash_console_extract.js` once in the console of a fresh, signed-out public storefront. It downloads JSONL from embedded page state and rendered products. Page state can contain unrelated records.

Run `python -m price_compare ingest store.jsonl > offers.json`. Review each price and package, change `canonical_id` to the corresponding basket key and set `match_status` to `confirmed` for compatible offers only. Then run `python -m price_compare plan basket.json --offers offers.json`.
