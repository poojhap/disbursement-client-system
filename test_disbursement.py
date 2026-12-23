import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal

from disbursement import DisbursementSystem, route_request


def request(**changes):
    values = {
        "amount": "100.00",
        "payee_type": "First party",
        "payee_age": 30,
        "days_since_contact_change": None,
        "account_restriction": False,
        "exploitation_concern": False,
        "method": "ACH",
    }
    values.update(changes)
    return values


class RoutingTests(unittest.TestCase):
    def test_priority_and_boundaries(self):
        cases = [
            (request(account_restriction=True, exploitation_concern=True), ("Hold", "HLD-RESTRICT")),
            (request(exploitation_concern=True, amount="300000.00"), ("Hold", "HLD-EXPLOIT")),
            (request(amount="250000.00", days_since_contact_change=1), ("Supervisor approval", "SUP-LARGE")),
            (request(amount="249999.99"), ("Straight through", "STP")),
            (request(amount="50000.00", payee_type="Third party", payee_age=29), ("Supervisor approval", "SUP-NEWPAYEE")),
            (request(amount="50000.00", payee_type="Third party", payee_age=30), ("Straight through", "STP")),
            (request(days_since_contact_change=15), ("Callback", "CBK-CONTACT")),
            (request(days_since_contact_change=16), ("Straight through", "STP")),
            (request(amount="10000.00", payee_type="Third party", method="Wire"), ("Callback", "CBK-3P-WIRE")),
            (request(amount="9999.99", payee_type="Third party", method="Wire"), ("Straight through", "STP")),
        ]
        for inputs, expected in cases:
            with self.subTest(inputs=inputs):
                self.assertEqual(route_request(inputs), expected)

    def test_missing_and_unreadable_inputs_hold_even_with_restriction(self):
        for key in request():
            invalid = request(account_restriction=True)
            del invalid[key]
            with self.subTest(key=key):
                self.assertEqual(route_request(invalid), ("Hold", "HLD-DATA"))
        for changes in (
            {"amount": "1.001"}, {"amount": "NaN"}, {"amount": -1},
            {"payee_age": True}, {"days_since_contact_change": -1},
            {"account_restriction": "No"}, {"method": "wire"},
        ):
            self.assertEqual(route_request(request(**changes)), ("Hold", "HLD-DATA"))
        self.assertEqual(route_request(request(), Decimal("99.00")), ("Hold", "HLD-DATA"))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp.name, "records.sqlite")
        self.system = DisbursementSystem(self.path)

    def tearDown(self):
        self.system.close()
        self.temp.cleanup()

    def submit(self, values, payee="payee-1", actor="entry"):
        return self.system.submit("2026-01-02", payee, actor, values)

    def test_splits_are_combined_and_date_is_frozen(self):
        first = self.submit(request(amount="6000.00", payee_type="Third party", method="Wire"))
        second = self.submit(request(amount="4000.00", payee_type="Third party", method="Wire"))
        other = self.submit(request(amount="1.00"), payee="payee-2")
        self.assertIsNone(self.system.get_request(first)["route"])
        self.system.close_business_date("2026-01-02", "closer")
        for request_id in (first, second):
            item = self.system.get_request(request_id)
            self.assertEqual((item["route"], item["reason"], item["combined_amount"]),
                             ("Callback", "CBK-3P-WIRE", "10000.00"))
            self.assertIsNone(item["released_by"])
        self.assertEqual(self.system.get_request(other)["released_by"], "SYSTEM")
        with self.assertRaises(ValueError):
            self.submit(request())

    def test_bad_amount_holds_all_requests_for_same_payee(self):
        first = self.submit(request(amount="100.00"))
        second = self.submit(request(amount="bad"))
        self.system.close_business_date("2026-01-02", "closer")
        for request_id in (first, second):
            self.assertEqual(self.system.get_request(request_id)["reason"], "HLD-DATA")
            with self.assertRaises(ValueError):
                self.system.complete_review(request_id, "legal-1", "legal", "lifted")

    def test_non_json_input_is_recorded_and_held(self):
        first = self.submit(request())
        second = self.submit(request(amount=float("nan")))
        self.system.close_business_date("2026-01-02", "closer")
        for request_id in (first, second):
            self.assertEqual(self.system.get_request(request_id)["reason"], "HLD-DATA")
        self.assertIn("nan", self.system.get_request(second)["inputs"]["unreadable_input"])

    def test_callback_hold_and_lift(self):
        item = self.submit(request(days_since_contact_change=0))
        self.system.close_business_date("2026-01-02", "closer")
        with self.assertRaises(ValueError):
            self.system.complete_review(item, "associate", "operations", "approved")
        self.system.complete_review(item, "associate", "operations", "unanswered")
        self.assertEqual(self.system.get_request(item)["reason"], "HLD-CALLBACK")
        with self.assertRaises(ValueError):
            self.system.complete_review(item, "associate", "operations", "confirmed")
        self.system.complete_review(item, "legal-1", "legal", "lifted")
        self.assertEqual(self.system.get_request(item)["released_by"], "legal-1")

    def test_supervisor_independence_and_escalation(self):
        item = self.submit(request(days_since_contact_change=1))
        self.system.close_business_date("2026-01-02", "closer")
        self.system.raise_route(item, "Supervisor approval", "manager")
        with self.assertRaises(ValueError):
            self.system.raise_route(item, "Callback", "manager")
        with self.assertRaises(ValueError):
            self.system.complete_review(item, "entry", "supervisor", "approved")
        self.system.complete_review(item, "supervisor-1", "supervisor", "approved")
        self.assertEqual(self.system.get_request(item)["released_by"], "supervisor-1")
        with self.assertRaises(ValueError):
            self.system.raise_route(item, "Hold", "manager")

    def test_persistence_and_audit(self):
        item = self.submit(request(days_since_contact_change=2))
        self.system.close_business_date("2026-01-02", "closer")
        self.system.complete_review(item, "associate", "operations", "confirmed")
        self.system.close()
        self.system = DisbursementSystem(self.path)
        row = self.system.get_request(item)
        self.assertEqual((row["procedure_version"], row["inputs"], row["released_by"]),
                         ("0.1 (draft)", request(days_since_contact_change=2), "associate"))
        actions = [r["action"] for r in self.system.db.execute(
            "SELECT action FROM events WHERE request_id = ? ORDER BY id", (item,)
        )]
        self.assertEqual(actions, ["entered", "routed", "confirmed", "released"])
        self.assertEqual(self.system.get_payments(item)[0]["status"], "simulated_sent")

    def test_existing_database_is_migrated_without_changing_records(self):
        path = os.path.join(self.temp.name, "old.sqlite")
        connection = sqlite3.connect(path)
        connection.executescript("""
            CREATE TABLE requests (
                id INTEGER PRIMARY KEY,
                business_date TEXT NOT NULL, payee_id TEXT NOT NULL,
                entered_by TEXT NOT NULL, inputs TEXT NOT NULL,
                procedure_version TEXT NOT NULL, combined_amount TEXT,
                route TEXT, reason TEXT, released_by TEXT, released_at TEXT
            );
            INSERT INTO requests (business_date, payee_id, entered_by, inputs, procedure_version)
            VALUES ('2026-01-02', 'old-payee', 'entry', '{}', '1.0');
        """)
        connection.close()
        migrated = DisbursementSystem(path)
        try:
            row = migrated.get_request(1)
            self.assertEqual(row["procedure_version"], "1.0")
            self.assertIsNone(row["policy_variant"])
            self.assertIsNone(row["submitted_inputs"])
            self.assertEqual(migrated.get_payments(1), [])
        finally:
            migrated.close()


if __name__ == "__main__":
    unittest.main()
