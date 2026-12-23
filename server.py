"""Local REST API for the synthetic disbursement application."""

import argparse
import json
import logging
import mimetypes
import re
import sqlite3
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from disbursement import DisbursementSystem


MAX_BODY = 1024 * 1024
FRONTEND_DIR = Path(__file__).resolve().parent / "frontend" / "dist"


def _json_compatible(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_compatible(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_compatible(item) for item in value]
    return value


def _invalid_json_number(value):
    raise ValueError(f"invalid JSON number: {value}")


def _routing_inputs(inputs):
    if not isinstance(inputs, dict):
        return inputs
    names = {
        "amount": "amount",
        "payee_type": "payee_type",
        "payee_age_days": "payee_age",
        "days_since_contact_change": "days_since_contact_change",
        "account_restricted": "account_restriction",
        "exploitation_concern": "exploitation_concern",
        "method": "method",
    }
    result = {target: inputs[source] for source, target in names.items() if source in inputs}
    for field, options in (
        ("payee_type", {"first_party": "First party", "third_party": "Third party"}),
        ("method", {"wire": "Wire", "ach": "ACH", "check": "Check"}),
    ):
        if field in result:
            value = result[field]
            result[field] = options.get(value) if isinstance(value, str) else None
    amount = result.get("amount")
    if type(amount) in (int, float, Decimal):
        try:
            decimal_amount = Decimal(str(amount))
            cents = decimal_amount.quantize(Decimal("0.01"))
            if decimal_amount.is_finite() and decimal_amount == cents:
                result["amount"] = format(cents, "f")
        except InvalidOperation:
            pass
    return _json_compatible(result)


class APIHandler(BaseHTTPRequestHandler):
    server_version = "DisbursementDemo/1.0"

    def _respond(self, status, data):
        body = json.dumps(data, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = self.headers.get("Content-Length")
        if length is None or not length.isascii() or not length.isdigit():
            raise ValueError("Content-Length is required")
        length = int(length)
        if length > MAX_BODY:
            raise ValueError("request body is too large")
        try:
            body = json.loads(
                self.rfile.read(length).decode("utf-8"),
                parse_float=Decimal,
                parse_constant=_invalid_json_number,
            )
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("body must be valid JSON") from None
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        return body

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, verb):
        system = None
        try:
            path = urlsplit(self.path).path
            if verb == "GET" and (path == "/" or re.fullmatch(r"/assets/[A-Za-z0-9_.-]+", path)):
                file_path = FRONTEND_DIR / ("index.html" if path == "/" else path.lstrip("/"))
                if not file_path.is_file():
                    self._respond(404, {"error": "frontend not built; run npm install and npm run build in frontend"})
                    return
                body = file_path.read_bytes()
                self.send_response(200)
                content_type = "text/javascript" if file_path.suffix == ".js" else mimetypes.guess_type(file_path.name)[0]
                self.send_header("Content-Type", content_type or "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if verb == "GET" and path == "/health":
                system = DisbursementSystem(self.server.database)
                self._respond(200, {"status": "ok"})
                return
            system = DisbursementSystem(self.server.database)
            if verb == "GET" and path == "/requests":
                self._respond(200, {"requests": system.list_requests()})
                return
            if verb == "GET" and path == "/payments":
                self._respond(200, {"payments": system.list_payments()})
                return
            if verb == "POST" and path == "/requests/batch":
                body = self._body()
                requests = body.get("requests")
                if not isinstance(requests, list):
                    raise ValueError("requests must be a non-empty list")
                prepared = []
                for item in requests:
                    if not isinstance(item, dict):
                        raise ValueError("each request must be an object")
                    inputs = item.get("inputs")
                    prepared.append({
                        "payee_id": item.get("payee_id"),
                        "entered_by": item.get("entered_by"),
                        "inputs": _routing_inputs(inputs),
                        "submitted_inputs": _json_compatible(inputs),
                    })
                ids = system.submit_batch(body.get("business_date"), prepared)
                self._respond(201, {"request_ids": ids})
                return
            match = re.fullmatch(r"/business-dates/(\d{4}-\d{2}-\d{2})/close", path)
            if verb == "POST" and match:
                body = self._body()
                system.close_business_date(match.group(1), body.get("actor"))
                self._respond(200, {"business_date": match.group(1), "status": "closed"})
                return
            match = re.fullmatch(r"/requests/([1-9][0-9]*)(?:/(events|payments|review|escalate))?", path)
            if match:
                request_id = int(match.group(1))
                action = match.group(2)
                if verb == "GET" and action is None:
                    self._respond(200, system.get_request(request_id))
                    return
                if verb == "GET" and action == "events":
                    self._respond(200, {"events": system.get_events(request_id)})
                    return
                if verb == "GET" and action == "payments":
                    self._respond(200, {"payments": system.get_payments(request_id)})
                    return
                if verb == "POST" and action in ("review", "escalate"):
                    body = self._body()
                    if action == "review":
                        system.complete_review(request_id, body.get("actor"), body.get("role"), body.get("outcome"))
                    else:
                        system.raise_route(request_id, body.get("route"), body.get("actor"))
                    self._respond(200, system.get_request(request_id))
                    return
            self._respond(404, {"error": "endpoint not found"})
        except ValueError as exc:
            self._respond(404 if str(exc) == "unknown request" else 400, {"error": str(exc)})
        except (sqlite3.Error, OSError):
            logging.exception("Request processing failed")
            self._respond(500, {"error": "request processing failed"})
        finally:
            if system is not None:
                system.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="disbursements.sqlite")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), APIHandler)
    server.database = args.database
    print(f"Serving on http://{args.host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
