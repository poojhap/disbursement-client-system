# Disbursement client system

Synthetic reference implementation of the disbursement policy, procedure version
`1.0`. The thresholds and codes are invented for the Rules Hub demo, not firm
policy. Do not use real client data.

Requires Python 3 and uses only the standard library. Run the tests with
`python3 -m unittest -v`.

```python
from disbursement import DisbursementSystem

system = DisbursementSystem("disbursements.sqlite")
request_id = system.submit("2026-01-02", "payee-123", "entry-user", {
    "amount": "10000.00",  # US dollars, exactly two decimal places
    "payee_type": "Third party",  # or "First party"
    "payee_age": 30,  # calendar days
    "days_since_contact_change": None,  # calendar days, or None if no change
    "account_restriction": False,
    "exploitation_concern": False,
    "method": "Wire",  # "Wire", "ACH", or "Check"
})
system.close_business_date("2026-01-02", "operations-user")
print(system.get_request(request_id)["reason"])  # CBK-3P-WIRE
system.complete_review(request_id, "associate", "operations", "confirmed")
system.close()
```

Only submit outgoing client cash disbursements by wire, ACH, or check. Internal
household journals, securities transfers and fee debits are out of scope.
Supply a stable payee identifier that uniquely identifies the same payee across
all requests, and a business date in `YYYY-MM-DD` form. Days are calendar days
from the event to that date; today is zero. Every routing input is required,
including an explicit `None` when there is no contact change on record.
Missing or unreadable inputs result in `HLD-DATA`. If an amount is unreadable,
all requests for that payee and date are held because their total is unknown.
Inputs that cannot be JSON-encoded are stored as a diagnostic representation
and treated as unreadable, not interpreted or guessed.

Enter **all** requests for a business date before calling
`close_business_date`. Closing atomically freezes that date, sums amounts for
each payee, routes each request using the sum, and releases straight-through
requests as `SYSTEM`. Later submissions for that date are rejected; a production
integration needs a reliable cutoff and must not release payments before all
same-day requests are known. Prior to closing, requests are not routed or
released.

For callbacks, an operations associate must call the phone number on file
before the latest contact change and confirm the payee and amount. Record the
result with `complete_review(id, actor, "operations", outcome)`, where outcome
is `confirmed`, `failed`, or `unanswered`. Failure or no answer creates a hold.
A supervisor other than the entrant can record approval with role
`"supervisor"` and outcome `"approved"`. Compliance or legal may lift a hold
and release it using role `"compliance"` or `"legal"` and outcome `"lifted"`.
Data holds cannot be released by this sample: correct and resubmit them through
an appropriate operational process. A pending route can be raised, never lowered,
with `raise_route(id, route, actor)`. Manual escalation uses `CBK-MANUAL`,
`SUP-MANUAL`, or `HLD-MANUAL`; callback failure uses `HLD-CALLBACK`.

SQLite stores the input values, combined amount, current route and reason,
procedure version, releaser and time, and an event history. Retain the database
and backups for at least seven years, with appropriate access controls and
recovery procedures; this sample does not automatically delete records.
This is a reference model, not a payment system: it does not send money, perform
authentication, verify roles or callback evidence, enforce retention against
external deletion, or integrate with a system of record. A deployment must
provide those controls and protect the SQLite database from unauthorized changes.
