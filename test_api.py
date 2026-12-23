import http.client
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from server import APIHandler


def inputs(**changes):
    value = {
        "amount": "500.00",
        "payee_type": "first_party",
        "payee_age_days": 365,
        "days_since_contact_change": None,
        "account_restricted": False,
        "exploitation_concern": False,
        "method": "ach",
    }
    value.update(changes)
    return value


class APITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), APIHandler)
        self.server.database = os.path.join(self.temp.name, "records.sqlite")
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.temp.cleanup()

    def call(self, method, path, body=None):
        conn = http.client.HTTPConnection(*self.server.server_address)
        try:
            data = json.dumps(body) if body is not None else None
            conn.request(method, path, data, {"Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def batch(self, entries):
        return self.call("POST", "/requests/batch", {"business_date": "2026-12-22", "requests": entries})

    def close_date(self):
        return self.call("POST", "/business-dates/2026-12-22/close", {"actor": "closer"})

    def entry(self, payee, values, actor="entry"):
        return {"payee_id": payee, "entered_by": actor, "inputs": values}

    def test_request_and_payment_lists_reflect_persisted_workflow(self):
        status, result = self.batch([self.entry("payee", inputs())])
        self.assertEqual(status, 201)
        request_id = result["request_ids"][0]
        status, listing = self.call("GET", "/requests")
        self.assertEqual(status, 200)
        self.assertEqual([row["id"] for row in listing["requests"]], [request_id])
        self.assertEqual(self.call("GET", "/payments"), (200, {"payments": []}))
        self.assertEqual(self.close_date()[0], 200)
        status, listing = self.call("GET", "/payments")
        self.assertEqual(status, 200)
        self.assertEqual([(row["payee_id"], row["amount"]) for row in listing["payments"]],
                         [("payee", "500.00")])

    def test_frontend_serves_only_index_and_assets(self):
        dist = Path(self.temp.name) / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("<html>workbench</html>", encoding="utf-8")
        (dist / "assets" / "app.js").write_text("console.log('workbench')", encoding="utf-8")
        (dist / "private.txt").write_text("not public", encoding="utf-8")
        with patch("server.FRONTEND_DIR", dist):
            conn = http.client.HTTPConnection(*self.server.server_address)
            try:
                conn.request("GET", "/")
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn(b"workbench", response.read())
                conn.request("GET", "/assets/app.js")
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("Content-Type"), "text/javascript")
                response.read()
                conn.request("GET", "/private.txt")
                response = conn.getresponse()
                self.assertEqual(response.status, 404)
                response.read()
                conn.request("GET", "/assets/../private.txt")
                response = conn.getresponse()
                self.assertEqual(response.status, 404)
                response.read()
            finally:
                conn.close()

    def test_documented_golden_cases_through_api(self):
        cases = [
            ("GT-01", inputs(account_restricted=True, amount=300000.00, method="wire"), "HLD-RESTRICT"),
            ("GT-02", inputs(exploitation_concern=True, amount=5000.00), "HLD-EXPLOIT"),
            ("GT-03", inputs(amount=250000.00, days_since_contact_change=3), "SUP-LARGE"),
            ("GT-04", inputs(amount="249999.99", method="wire"), "STP"),
            ("GT-05", inputs(amount=50000.00, payee_type="third_party", payee_age_days=29), "SUP-NEWPAYEE"),
            ("GT-06", inputs(amount=80000.00, payee_type="third_party", payee_age_days=30, method="wire"), "CBK-3P-WIRE"),
            ("GT-07", inputs(days_since_contact_change=15), "CBK-CONTACT"),
            ("GT-08", inputs(days_since_contact_change=16), "STP"),
            ("GT-09", inputs(amount=10000.00, payee_type="third_party", method="wire"), "CBK-3P-WIRE"),
            ("GT-10", inputs(amount="9999.99", payee_type="third_party", method="wire"), "STP"),
            ("GT-11", inputs(amount=None, payee_type="third_party", payee_age_days=10, method="wire"), "HLD-DATA"),
        ]
        status, result = self.batch([self.entry(name, value) for name, value, _ in cases])
        self.assertEqual(status, 201)
        self.assertEqual(self.close_date()[0], 200)
        for request_id, (name, value, expected) in zip(result["request_ids"], cases):
            with self.subTest(case=name):
                status, request = self.call("GET", f"/requests/{request_id}")
                self.assertEqual(status, 200)
                self.assertEqual(request["reason"], expected)
                expected_input = json.loads(json.dumps(value), parse_float=str)
                self.assertEqual(request["submitted_inputs"], expected_input)

    def test_split_callback_sends_one_payment_per_method_and_is_audited(self):
        status, result = self.batch([
            self.entry("shared", inputs(amount="5.00", method="ach")),
            self.entry("shared", inputs(amount="7.00", method="ach")),
            self.entry("shared", inputs(amount="3.00", method="wire")),
        ])
        self.assertEqual(status, 201)
        ids = result["request_ids"]
        self.assertEqual(self.close_date()[0], 200)
        for request_id in ids:
            _, request = self.call("GET", f"/requests/{request_id}")
            self.assertEqual((request["route"], request["reason"], request["combined_amount"]),
                             ("Callback", "CBK-SPLIT", "15.00"))
            self.assertEqual(self.call("GET", f"/requests/{request_id}/payments")[1]["payments"], [])
        status, _ = self.call("POST", f"/requests/{ids[1]}/review", {
            "actor": "associate", "role": "operations", "outcome": "confirmed",
        })
        self.assertEqual(status, 200)
        _, ach = self.call("GET", f"/requests/{ids[0]}/payments")
        _, ach2 = self.call("GET", f"/requests/{ids[1]}/payments")
        _, wire = self.call("GET", f"/requests/{ids[2]}/payments")
        self.assertEqual(ach["payments"], ach2["payments"])
        self.assertEqual([(p["method"], p["amount"], p["status"]) for p in ach["payments"]],
                         [("ACH", "12.00", "simulated_sent")])
        self.assertEqual([(p["method"], p["amount"]) for p in wire["payments"]], [("Wire", "3.00")])
        _, events = self.call("GET", f"/requests/{ids[0]}/events")
        self.assertEqual([event["action"] for event in events["events"]], ["entered", "routed", "confirmed", "released"])
        self.assertEqual(self.call("POST", f"/requests/{ids[0]}/review", {
            "actor": "associate", "role": "operations", "outcome": "confirmed",
        })[0], 400)

    def test_split_preserves_stricter_routes_and_supervisor_independence(self):
        _, result = self.batch([
            self.entry("large", inputs(amount="125000.00"), "first-entry"),
            self.entry("large", inputs(amount="125000.00"), "second-entry"),
            self.entry("restricted", inputs(amount="10.00", account_restricted=True)),
            self.entry("restricted", inputs(amount="10.00")),
        ])
        ids = result["request_ids"]
        self.assertEqual(self.close_date()[0], 200)
        for request_id in ids[:2]:
            self.assertEqual(self.call("GET", f"/requests/{request_id}")[1]["reason"], "SUP-LARGE")
        for request_id in ids[2:]:
            self.assertEqual(self.call("GET", f"/requests/{request_id}")[1]["reason"], "HLD-RESTRICT")
        self.assertEqual(self.call("POST", f"/requests/{ids[0]}/review", {
            "actor": "second-entry", "role": "supervisor", "outcome": "approved",
        })[0], 400)
        self.assertEqual(self.call("POST", f"/requests/{ids[0]}/review", {
            "actor": "independent", "role": "supervisor", "outcome": "approved",
        })[0], 200)
        self.assertEqual(self.call("GET", f"/requests/{ids[1]}/payments")[1]["payments"][0]["amount"], "250000.00")

    def test_invalid_input_holds_group_and_batch_is_atomic(self):
        status, _ = self.batch([self.entry("ok", inputs()), self.entry("", inputs())])
        self.assertEqual(status, 400)
        self.assertEqual(self.close_date()[0], 400)
        _, result = self.batch([
            self.entry("bad", inputs(amount="1.00")),
            self.entry("bad", inputs(amount=None)),
        ])
        self.assertEqual(self.close_date()[0], 200)
        for request_id in result["request_ids"]:
            self.assertEqual(self.call("GET", f"/requests/{request_id}")[1]["reason"], "HLD-DATA")
            self.assertEqual(self.call("GET", f"/requests/{request_id}/payments")[1]["payments"], [])
            self.assertEqual(self.call("POST", f"/requests/{request_id}/review", {
                "actor": "legal", "role": "legal", "outcome": "lifted",
            })[0], 400)

    def test_numeric_amount_preserves_decimal_precision(self):
        body = (
            '{"business_date":"2026-12-22","requests":[{"payee_id":"large",'
            '"entered_by":"entry","inputs":{"amount":9007199254740993.00,'
            '"payee_type":"first_party","payee_age_days":30,'
            '"days_since_contact_change":null,"account_restricted":false,'
            '"exploitation_concern":false,"method":"ach"}}]}'
        )
        conn = http.client.HTTPConnection(*self.server.server_address)
        try:
            conn.request("POST", "/requests/batch", body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            self.assertEqual(response.status, 201)
            request_id = json.loads(response.read())["request_ids"][0]
        finally:
            conn.close()
        self.assertEqual(self.close_date()[0], 200)
        request = self.call("GET", f"/requests/{request_id}")[1]
        self.assertEqual(request["inputs"]["amount"], "9007199254740993.00")
        self.assertEqual(request["combined_amount"], "9007199254740993.00")
        self.assertEqual(request["reason"], "SUP-LARGE")

    def test_failed_callback_and_escalation_apply_to_the_group(self):
        _, result = self.batch([
            self.entry("shared", inputs()), self.entry("shared", inputs()),
            self.entry("escalated", inputs()), self.entry("escalated", inputs()),
        ])
        first, second, third, fourth = result["request_ids"]
        self.assertEqual(self.close_date()[0], 200)
        self.assertEqual(self.call("POST", f"/requests/{first}/review", {
            "actor": "associate", "role": "operations", "outcome": "unanswered",
        })[0], 200)
        self.assertEqual(self.call("GET", f"/requests/{second}")[1]["reason"], "HLD-CALLBACK")
        self.assertEqual(self.call("POST", f"/requests/{second}/review", {
            "actor": "legal", "role": "legal", "outcome": "lifted",
        })[0], 200)
        self.assertEqual(self.call("GET", f"/requests/{first}/payments")[1]["payments"][0]["amount"], "1000.00")
        self.assertEqual(self.call("POST", f"/requests/{third}/escalate", {
            "actor": "manager", "route": "Supervisor approval",
        })[0], 200)
        self.assertEqual(self.call("GET", f"/requests/{fourth}")[1]["reason"], "SUP-MANUAL")
        self.assertEqual(self.call("POST", f"/requests/{fourth}/review", {
            "actor": "supervisor", "role": "supervisor", "outcome": "approved",
        })[0], 200)


if __name__ == "__main__":
    unittest.main()
