"""Synthetic disbursement routing and review reference implementation."""

import json
import re
import sqlite3
from datetime import date, datetime, timezone
from decimal import Decimal


PROCEDURE_VERSION = "1.0"
ROUTE_ORDER = ("Straight through", "Callback", "Supervisor approval", "Hold")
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
        """)

    def close(self):
        self.db.close()

    def submit(self, business_date, payee_id, entered_by, inputs):
        """Enter a request before the business date is closed."""
        try:
            if not isinstance(business_date, str) or date.fromisoformat(business_date).isoformat() != business_date:
                raise ValueError
        except ValueError:
            raise ValueError("business_date must be YYYY-MM-DD") from None
        _required_text(payee_id, "payee_id")
        _required_text(entered_by, "entered_by")
        try:
            encoded = json.dumps(inputs, allow_nan=False)
        except (TypeError, ValueError, OverflowError, RecursionError):
            try:
                description = repr(inputs)
            except Exception:
                description = "<unreadable input>"
            encoded = json.dumps({"unreadable_input": description})
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.db.execute("SELECT 1 FROM closed_dates WHERE business_date = ?", (business_date,)).fetchone():
                raise ValueError("business date is already closed")
            cursor = self.db.execute(
                "INSERT INTO requests (business_date, payee_id, entered_by, inputs, procedure_version) VALUES (?, ?, ?, ?, ?)",
                (business_date, payee_id, entered_by, encoded, PROCEDURE_VERSION),
            )
            self._event(cursor.lastrowid, entered_by, "entered", None, None)
            self.db.commit()
            return cursor.lastrowid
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
            totals = {}
            for row in rows:
                inputs = json.loads(row["inputs"])
                amount = _amount(inputs.get("amount")) if isinstance(inputs, dict) else None
                key = row["payee_id"]
                if key not in totals:
                    totals[key] = 0
                if amount is None:
                    totals[key] = None
                elif totals[key] is not None:
                    totals[key] += int(inputs["amount"].replace(".", ""))
            self.db.execute("INSERT INTO closed_dates VALUES (?, ?)", (business_date, _now()))
            for row in rows:
                cents = totals[row["payee_id"]]
                total = Decimal(f"{cents // 100}.{cents % 100:02}") if cents is not None else None
                route, reason = (
                    route_request(json.loads(row["inputs"]), total)
                    if total is not None else ("Hold", "HLD-DATA")
                )
                released_by = "SYSTEM" if route == "Straight through" else None
                self.db.execute(
                    "UPDATE requests SET combined_amount = ?, route = ?, reason = ?, released_by = ?, released_at = ? WHERE id = ?",
                    (str(total) if total is not None else None, route, reason,
                     released_by, _now() if released_by else None, row["id"]),
                )
                self._event(row["id"], actor, "routed", route, reason)
                if released_by:
                    self._event(row["id"], released_by, "released", route, reason)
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
        return result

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
            self.db.execute("UPDATE requests SET route = ?, reason = ? WHERE id = ?", (route, reason, request_id))
            self._event(request_id, actor, "escalated", route, reason)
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
            if route == "Callback" and role == "operations" and outcome in ("confirmed", "failed", "unanswered"):
                if outcome != "confirmed":
                    route, reason = "Hold", "HLD-CALLBACK"
                    self.db.execute("UPDATE requests SET route = ?, reason = ? WHERE id = ?", (route, reason, request_id))
                    self._event(request_id, actor, "callback " + outcome, route, reason)
                    self.db.commit()
                    return
            elif route == "Supervisor approval" and role == "supervisor" and outcome == "approved" and actor != row["entered_by"]:
                pass
            elif route == "Hold" and role in ("compliance", "legal") and outcome == "lifted" and reason != "HLD-DATA":
                pass
            else:
                raise ValueError("invalid review or insufficient authority")
            self.db.execute(
                "UPDATE requests SET released_by = ?, released_at = ? WHERE id = ?",
                (actor, _now(), request_id),
            )
            self._event(request_id, actor, outcome, route, reason)
            self._event(request_id, actor, "released", route, reason)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
