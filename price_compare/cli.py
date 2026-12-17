"""Read local JSON, emit JSON to standard output and avoid writing user state."""

import argparse
from contextlib import ExitStack
from itertools import chain
import json
import sys

from .engine import compare_plans, quote_basket
from .importer import read_exports
from .planner import plan_basket, plan_basket_exact


def evaluate(command, payload, limit=5, candidates=None):
    if command == "compare":
        if not isinstance(payload, list):
            raise ValueError("Expected an array of plans")
        return compare_plans(payload)
    if not isinstance(payload, dict):
        raise ValueError("Expected an object")
    if command == "quote":
        return quote_basket(payload["basket"], payload.get("scenario", {})).as_dict()
    planner = plan_basket_exact if command == "plan" else plan_basket
    offers = candidates if candidates is not None else payload["candidates"]
    return planner(payload["basket"], offers, payload.get("scenarios", {}), max_plans=limit)


def main():
    parser = argparse.ArgumentParser(description="Estimate shopping costs using local files")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("plan", "bounded", "quote", "compare"):
        sub = commands.add_parser(command)
        sub.add_argument("file", help="JSON file or - for standard input")
        if command in ("plan", "bounded"):
            sub.add_argument("--limit", type=int, default=5, help="number of plans to return")
            sub.add_argument("--offers", help="separate JSON candidate list")
    ingest = commands.add_parser("ingest", help="prepare DoorDash JSONL for review")
    ingest.add_argument("exports", nargs="+", help="JSONL files")
    args = parser.parse_args()
    try:
        with ExitStack() as stack:
            def source(path):
                return sys.stdin if path == "-" else stack.enter_context(open(path, encoding="utf-8-sig"))

            if args.command == "ingest":
                result = read_exports(chain.from_iterable(source(p) for p in args.exports))
            else:
                data = json.load(source(args.file))
                offers = json.load(source(args.offers)) if getattr(args, "offers", None) else None
                result = evaluate(args.command, data, getattr(args, "limit", 5), offers)
            print(json.dumps(result, indent=2, allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError) as exc:
        parser.error(str(exc))
