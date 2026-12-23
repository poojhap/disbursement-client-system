"""Synthetic disbursement routing and review reference implementation."""

import json
import re
import sqlite3
from datetime import date, datetime, timezone
from decimal import Decimal


PROCEDURE_VERSION = "0.1 (draft)"
POLICY_VARIANT = "split-callback-v1"
ROUTE_ORDER = ("Straight through", "Callback", "Supervisor approval", "Hold")
REASON_PRIORITY = {
    "HLD-DATA": 0, "HLD-RESTRICT": 1, "HLD-EXPLOIT": 2,
    "SUP-LARGE": 3, "SUP-NEWPAYEE": 4,
    "CBK-CONTACT": 5, "CBK-3P-WIRE": 6, "CBK-SPLIT": 7, "STP": 8,
}
_MONEY = re.compile(r"(?:0|[1-9][0-9]*)\.[0-9]{2}\Z")


def _amount(value):
    if not isinstance(value, str) or not _MONEY.fullmatch(value):
        return None
    amount = Decimal(value)
    return amount if amount > 0 else None


def _days(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def route_request(inputs, combined_amount=None):
    """Return (route, reason) for JSON-compatible inputs; invalid data is held."""
    if not isinstance(inputs, dict):
        return "Hold", "HLD-DATA"
    amount = _amount(inputs.get("amount"))
    contact = inputs.get("days_since_contact_change", "missing")
    if (
        amount is None
        or inputs.get("payee_type") not in ("First party", "Third party")
        or not _days(inputs.get("payee_age"))
        or (contact is not None and not _days(contact))
        or type(inputs.get("account_restriction")) is not bool
        or type(inputs.get("exploitation_concern")) is not bool
        or inputs.get("method") not in ("Wire", "ACH", "Check")
    ):
        return "Hold", "HLD-DATA"
    if combined_amount is not None:
        if not isinstance(combined_amount, Decimal) or not combined_amount.is_finite() or combined_amount < amount:
            return "Hold", "HLD-DATA"
        amount = combined_amount
    if inputs["account_restriction"]:
        return "Hold", "HLD-RESTRICT"
    if inputs["exploitation_concern"]:
        return "Hold", "HLD-EXPLOIT"
    if amount >= Decimal("250000.00"):
        return "Supervisor approval", "SUP-LARGE"
    if amount >= Decimal("50000.00") and inputs["payee_type"] == "Third party" and inputs["payee_age"] < 30:
        return "Supervisor approval", "SUP-NEWPAYEE"
    if contact is not None and contact <= 15:
        return "Callback", "CBK-CONTACT"
    if amount >= Decimal("10000.00") and inputs["payee_type"] == "Third party" and inputs["method"] == "Wire":
        return "Callback", "CBK-3P-WIRE"
    return "Straight through", "STP"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _required_text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")
    return value


class DisbursementSystem:
    """SQLite-backed demo. Callers must authenticate users and enforce roles."""

    def __init__(self, database):
        self.db = sqlite3.connect(database, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS closed_dates (
                business_date TEXT PRIMARY KEY, closed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY,
                business_date TEXT NOT NULL, payee_id TEXT NOT NULL,
                entered_by TEXT NOT NULL, inputs TEXT NOT NULL,
                procedure_version TEXT NOT NULL, combined_amount TEXT,
                route TEXT, reason TEXT, released_by TEXT, released_at TEXT
            );
            CREATE INDEX IF NOT EXISTS requests_group
                ON requests (business_date, payee_id);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, request_id INTEGER NOT NULL,
                occurred_at TEXT NOT NULL, actor TEXT NOT NULL,
                action TEXT NOT NULL, route TEXT, reason TEXT,
                FOREIGN KEY (request_id) REFERENCES requests(id)
            );
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY,
                business_date TEXT NOT NULL, payee_id TEXT NOT NULL,
                method TEXT NOT NULL, amount TEXT NOT NULL,
                status TEXT NOT NULL, sent_at TEXT NOT NULL,
                UNIQUE (business_date, payee_id, method)
            );
            CREATE TABLE IF NOT EXISTS payment_requests (
                payment_id INTEGER NOT NULL REFERENCES payments(id),
                request_id INTEGER NOT NULL UNIQUE REFERENCES requests(id),
                PRIMARY KEY (payment_id, request_id)
            );
        """)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(requests)")}
            if "submitted_inputs" not in columns:
                self.db.execute("ALTER TABLE requests ADD COLUMN submitted_inputs TEXT")
            if "policy_variant" not in columns:
                self.db.execute("ALTER TABLE requests ADD COLUMN policy_variant TEXT")
            self.db.commit()
        except Exception:
            self.db.rollback()
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def submit(self, business_date, payee_id, entered_by, inputs):
        """Enter a request before the business date is closed."""
        return self.submit_batch(business_date, [{
            "payee_id": payee_id, "entered_by": entered_by, "inputs": inputs,
        }])[0]

    def submit_batch(self, business_date, requests):
        """Atomically enter a non-empty batch of requests for one business date."""
        try:
            if not isinstance(business_date, str) or date.fromisoformat(business_date).isoformat() != business_date:
                raise ValueError
        except ValueError:
            raise ValueError("business_date must be YYYY-MM-DD") from None
        if not isinstance(requests, list) or not requests:
            raise ValueError("requests must be a non-empty list")
        entries = []
        for request in requests:
            if not isinstance(request, dict):
                raise ValueError("each request must be an object")
            payee_id = _required_text(request.get("payee_id"), "payee_id")
            entered_by = _required_text(request.get("entered_by"), "entered_by")
            inputs = request.get("inputs")
            try:
                encoded = json.dumps(inputs, allow_nan=False)
            except (TypeError, ValueError, OverflowError, RecursionError):
                try:
                    description = repr(inputs)
                except Exception:
                    description = "<unreadable input>"
                encoded = json.dumps({"unreadable_input": description})
            original = request.get("submitted_inputs", inputs)
            try:
                submitted = json.dumps(original, allow_nan=False)
            except (TypeError, ValueError, OverflowError, RecursionError):
                submitted = encoded
            entries.append((payee_id, entered_by, encoded, submitted))
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.db.execute("SELECT 1 FROM closed_dates WHERE business_date = ?", (business_date,)).fetchone():
                raise ValueError("business date is already closed")
            ids = []
            for payee_id, entered_by, encoded, submitted in entries:
                cursor = self.db.execute(
                    "INSERT INTO requests (business_date, payee_id, entered_by, inputs, procedure_version, submitted_inputs, policy_variant) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (business_date, payee_id, entered_by, encoded, PROCEDURE_VERSION, submitted, POLICY_VARIANT),
                )
                ids.append(cursor.lastrowid)
                self._event(cursor.lastrowid, entered_by, "entered", None, None)
            self.db.commit()
            return ids
        except Exception:
            self.db.rollback()
            raise

    def close_business_date(self, business_date, actor):
        """Freeze a complete business date, route all requests, and release STP."""
        _required_text(actor, "actor")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            rows = self.db.execute(
                "SELECT * FROM requests WHERE business_date = ? ORDER BY id", (business_date,)
            ).fetchall()
            if not rows:
                raise ValueError("no requests for business date")
            if self.db.execute("SELECT 1 FROM closed_dates WHERE business_date = ?", (business_date,)).fetchone():
                raise ValueError("business date is already closed")
            groups = {}
            for row in rows:
                groups.setdefault(row["payee_id"], []).append(row)
            self.db.execute("INSERT INTO closed_dates VALUES (?, ?)", (business_date, _now()))
            for payee_id, group in groups.items():
                values = [json.loads(row["inputs"]) for row in group]
                amounts = [_amount(value.get("amount")) if isinstance(value, dict) else None for value in values]
                if any(amount is None for amount in amounts):
                    total = None
                    route, reason = "Hold", "HLD-DATA"
                else:
                    cents = sum(int(value["amount"].replace(".", "")) for value in values)
                    total = Decimal(f"{cents // 100}.{cents % 100:02}")
                    decisions = [route_request(value, total) for value in values]
                    route, reason = min(decisions, key=lambda decision: REASON_PRIORITY[decision[1]])
                    if len(group) > 1 and route == "Straight through":
                        route, reason = "Callback", "CBK-SPLIT"
                for row in group:
                    self.db.execute(
                        "UPDATE requests SET combined_amount = ?, route = ?, reason = ? WHERE id = ?",
                        (str(total) if total is not None else None, route, reason, row["id"]),
                    )
                    self._event(row["id"], actor, "routed", route, reason)
                if route == "Straight through":
                    self._release_group(business_date, payee_id, "SYSTEM")
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    def get_request(self, request_id):
        row = self.db.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
        if row is None:
            raise ValueError("unknown request")
        result = dict(row)
        result["inputs"] = json.loads(result["inputs"])
        if result["submitted_inputs"] is not None:
            result["submitted_inputs"] = json.loads(result["submitted_inputs"])
        return result

    def get_events(self, request_id):
        self.get_request(request_id)
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM events WHERE request_id = ? ORDER BY id", (request_id,)
        )]

    def list_requests(self):
        return [self.get_request(row["id"]) for row in self.db.execute("SELECT id FROM requests ORDER BY id")]

    def list_payments(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM payments ORDER BY id")]

    def get_payments(self, request_id):
        self.get_request(request_id)
        return [dict(row) for row in self.db.execute(
            "SELECT p.* FROM payments p JOIN payment_requests pr ON pr.payment_id = p.id WHERE pr.request_id = ? ORDER BY p.id",
            (request_id,),
        )]

    def _group(self, row):
        return self.db.execute(
            "SELECT * FROM requests WHERE business_date = ? AND payee_id = ? ORDER BY id",
            (row["business_date"], row["payee_id"]),
        ).fetchall()

    def _release_group(self, business_date, payee_id, actor):
        rows = self.db.execute(
            "SELECT * FROM requests WHERE business_date = ? AND payee_id = ? ORDER BY id",
            (business_date, payee_id),
        ).fetchall()
        methods = {}
        for row in rows:
            inputs = json.loads(row["inputs"])
            method = inputs["method"]
            methods.setdefault(method, []).append(row)
        timestamp = _now()
        for method, group in methods.items():
            cents = sum(int(json.loads(row["inputs"])["amount"].replace(".", "")) for row in group)
            amount = f"{cents // 100}.{cents % 100:02}"
            cursor = self.db.execute(
                "INSERT INTO payments (business_date, payee_id, method, amount, status, sent_at) VALUES (?, ?, ?, ?, ?, ?)",
                (business_date, payee_id, method, amount, "simulated_sent", timestamp),
            )
            for row in group:
                self.db.execute("INSERT INTO payment_requests VALUES (?, ?)", (cursor.lastrowid, row["id"]))
                self.db.execute("UPDATE requests SET released_by = ?, released_at = ? WHERE id = ?",
                                (actor, timestamp, row["id"]))
                self._event(row["id"], actor, "released", row["route"], row["reason"])

    def _event(self, request_id, actor, action, route, reason):
        self.db.execute(
            "INSERT INTO events (request_id, occurred_at, actor, action, route, reason) VALUES (?, ?, ?, ?, ?, ?)",
            (request_id, _now(), actor, action, route, reason),
        )

    def raise_route(self, request_id, route, actor):
        """Raise, but never lower, a pending request's review route."""
        _required_text(actor, "actor")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.get_request(request_id)
            if row["released_at"] or row["route"] not in ROUTE_ORDER or route not in ROUTE_ORDER:
                raise ValueError("request cannot be escalated")
            if ROUTE_ORDER.index(route) <= ROUTE_ORDER.index(row["route"]):
                raise ValueError("route must be stricter")
            reason = {"Callback": "CBK-MANUAL", "Supervisor approval": "SUP-MANUAL", "Hold": "HLD-MANUAL"}[route]
            for member in self._group(row):
                self.db.execute("UPDATE requests SET route = ?, reason = ? WHERE id = ?", (route, reason, member["id"]))
                self._event(member["id"], actor, "escalated", route, reason)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    def complete_review(self, request_id, actor, role, outcome):
        """Record a callback, supervisor decision, or compliance/legal hold lift."""
        _required_text(actor, "actor")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.get_request(request_id)
            if row["released_at"] or row["route"] is None:
                raise ValueError("request is not awaiting review")
            route, reason = row["route"], row["reason"]
            group = self._group(row)
            if route == "Callback" and role == "operations" and outcome in ("confirmed", "failed", "unanswered"):
                if outcome != "confirmed":
                    route, reason = "Hold", "HLD-CALLBACK"
                    for member in group:
                        self.db.execute("UPDATE requests SET route = ?, reason = ? WHERE id = ?", (route, reason, member["id"]))
                        self._event(member["id"], actor, "callback " + outcome, route, reason)
                    self.db.commit()
                    return
            elif route == "Supervisor approval" and role == "supervisor" and outcome == "approved" and all(actor != member["entered_by"] for member in group):
                pass
            elif route == "Hold" and role in ("compliance", "legal") and outcome == "lifted" and reason != "HLD-DATA":
                pass
            else:
                raise ValueError("invalid review or insufficient authority")
            for member in group:
                self._event(member["id"], actor, outcome, route, reason)
            self._release_group(row["business_date"], row["payee_id"], actor)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
