"""Optional single-user basket editor. All requests are local and stateless."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from time import monotonic

from .importer import read_exports
from .planner import plan_basket_exact


def plan(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 500:
        raise ValueError("Enter between 1 and 500 offers.")
    items = {}
    candidates = []
    for row in rows:
        item = row["item"].strip()
        store = row["store"].strip()
        if not item or not store:
            raise ValueError("Enter an item and store for each offer.")
        count = int(row["quantity"])
        if count < 1 or items.setdefault(item, count) != count:
            raise ValueError("Use one positive quantity for each item across stores.")
        if len(items) > 32:
            raise ValueError("Use the command line for more than 32 different items.")
        candidates.append({
            "canonical_id": item,
            "merchant": store,
            "merchant_id": "store_" + store.encode("utf-8").hex(),
            "unit_price": row["price"],
            "scenario": {"id": "shelf"},
        })
    return plan_basket_exact({"items": items}, candidates, max_plans=5, deadline=monotonic() + 4)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    @property
    def authority(self):
        return "127.0.0.1:" + str(self.server.server_port)

    def reply(self, status, body, mime="application/json"):
        self.send_response_only(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != self.authority:
            return self.reply(403, b"{}")
        assets = {"/": ("basket.html", "text/html"), "/basket.js": ("basket.js", "text/javascript")}
        if self.path not in assets:
            return self.reply(404, b"{}")
        name, mime = assets[self.path]
        self.reply(200, Path(__file__).with_name(name).read_bytes(), mime)

    def do_POST(self):
        if (self.headers.get("Host") != self.authority
                or self.headers.get("Origin") != "http://" + self.authority
                or self.headers.get_content_type() != "application/json"):
            return self.reply(403, b"{}")
        if self.path not in {"/plan", "/ingest"}:
            return self.reply(404, b"{}")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 12 * 1024 * 1024:
                raise ValueError("Choose a smaller file.")
            data = json.loads(self.rfile.read(size))
            result = plan(data) if self.path == "/plan" else read_exports(data.splitlines())
            body = json.dumps(result, allow_nan=False).encode()
        except (TypeError, KeyError, AttributeError, ArithmeticError, RecursionError):
            return self.reply(400, b'{"error":"Check the file format and amounts."}')
        except ValueError as exc:
            return self.reply(400, json.dumps({"error": str(exc)}).encode())
        self.reply(200, body)


def main():
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
