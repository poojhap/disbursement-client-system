# Disbursement application: end-to-end guide

## 1. Purpose and scope

This application is a synthetic Python reference for testing disbursement
routing and comparing results with a rule engine. It accepts cash
disbursement requests, applies routing rules, records reviews, and creates
**simulated** payments and audit records in SQLite. It does not move money.

The policy covers outgoing cash by wire, ACH, or check. Internal household
journals, securities transfers, and fee debits are outside the intended
scope. The application does not independently identify these out-of-scope
transactions; the caller must submit only appropriate requests.

Users can work through the browser-based Disbursement Workbench or call the
REST API directly using PowerShell, an API client, or another application.
The application has no login or role verification; actor and role values are
caller-supplied labels. Use synthetic data only and do not expose the server
to untrusted networks.

The implemented decision table is based on procedure `DISB-ROUTE-001`,
version `0.1 (draft)`. The agreed `split-callback-v1` policy adds a minimum
callback for multiple requests to the same payee on the same business date.
That additional rule is **not** in the procedure's decision table.

## 2. System at a glance

```text
Operator in Vue browser interface  OR  API client
       |
       | same-origin JSON over HTTP
       v
server.py: REST API and input normalization
       |
       v
disbursement.py: batch submission, routing, review, simulated release
       |
       v
SQLite: requests, audit events, closed dates, payments and links
```

| Component | Responsibility |
| --- | --- |
| [frontend](frontend) | Vue single-page interface for batch entry, routing, review, payment and audit inspection. |
| [server.py](server.py) | Runs a standard-library HTTP server, accepts JSON, maps API field names to internal names, and returns JSON responses. |
| [disbursement.py](disbursement.py) | Validates routing facts, evaluates the policy, manages groups and reviews, and writes SQLite records transactionally. |
| SQLite database | Persists requests, events, date closures, simulated payments, and request-to-payment links. |
| [test_api.py](test_api.py), [test_disbursement.py](test_disbursement.py) | Exercise API and routing behavior, including the procedure's 11 golden examples. |

No separate payment provider, message queue, or external database is
involved.

### Technical stack

* **Frontend:** Vue 3 with JavaScript, single-file components, HTML and CSS.
  Vite builds static browser assets; npm manages frontend dependencies.
* **Backend:** Python 3 standard library, including `http.server`,
  `sqlite3`, and `decimal`. The same server serves the built frontend and
  the JSON REST API; no CORS proxy or separate frontend server is required.
* **Persistence:** SQLite file, with transactional writes and foreign keys.
* **Tests:** Python `unittest` and HTTP integration tests. No real payment
  processor, authentication provider, or third-party API is connected.

## 3. Start the application

Requirements: Python 3 with its standard library, plus Node.js 24 and npm to
install and build the frontend. The backend has no third-party Python
dependencies.

From the repository directory, build the interface:

```powershell
Set-Location frontend
npm ci
npm run build
Set-Location ..
```

Then start the application:

```powershell
python server.py --database disbursements.sqlite
```

Open `http://127.0.0.1:8000` in a browser. The default API address is the
same. Leave this terminal running and use a second terminal for API calls.
Stop the server with Ctrl+C. Optional `--host` and `--port` arguments change
the listening address. After changing frontend source, run `npm run build`
again. If the build is missing, the root URL reports how to build it.

Check connectivity:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
```

Expected response: `status` is `ok`. The database file and tables are
created if they do not exist; previously stored data remains on disk.
For a repeatable demonstration, use a fresh database path or a business date
that has not already been closed. Do not delete an existing database merely
to rerun the example.

### Browser workflow

1. Select **New batch**, enter the business date and at least one request,
   and add more requests with **Add another request**. Payee ID and entrant
   are required; unknown routing facts can be left missing and will be held.
2. Select **Submit batch**. Save the returned IDs if needed. Requests appear
   in the queue as **Not routed** until their date is closed.
3. In **Request queue**, enter the business date and closing actor, then
   select **Close date** and confirm. This action is irreversible in the
   demo and rejects later submissions for that date.
4. Select **View** beside a request to inspect its route, reason, submitted
   inputs, audit history, and linked simulated payments. Pending groups can
   be reviewed or escalated from the details panel. The action applies to
   every request for that payee and date.
5. Use search, status filtering, and **Refresh** to inspect saved requests.
   The interface does not verify identities or perform actual callbacks.

The PowerShell walkthrough below is an alternative way to perform the same
workflow.

## 4. Inputs and user responsibilities

A batch has one `business_date` and one or more requests. Each request has a
`payee_id`, an `entered_by` label, and an `inputs` object with seven routing
facts.

| Field | Accepted value | Meaning |
| --- | --- | --- |
| `business_date` | `YYYY-MM-DD` | Date used to group requests and interpret the day counts. |
| `payee_id` | Nonempty string | Stable identifier for the same payee across requests. |
| `entered_by` | Nonempty string | Label for the person who entered the request. |
| `inputs.amount` | Positive USD amount, such as `"6000.00"` or JSON number `6000`; no fractional cents | Gross amount of this request. A string must have exactly two decimal places. |
| `inputs.payee_type` | `first_party` or `third_party` | First party means an account in the client's own name at another firm; otherwise third party. |
| `inputs.payee_age_days` | Nonnegative integer | Calendar days since the payee was added; zero includes a one-time payee. |
| `inputs.days_since_contact_change` | Nonnegative integer or explicit `null` | Days since address, phone, or email changed; `null` means no change is on record. |
| `inputs.account_restricted` | Boolean | Whether a legal hold, deceased flag, or freeze exists. |
| `inputs.exploitation_concern` | Boolean | Whether staff recorded an exploitation concern. |
| `inputs.method` | `wire`, `ach`, or `check` | Payment method. |

The caller supplies the day counts; the server does not calculate them from
event dates. Days are calendar days from the event date to the business date,
so a change made that day is zero.

Business date, payee ID, and entrant must be valid to enter the batch. Missing
or invalid **routing facts** can be recorded, but the affected group is
routed to `Hold / HLD-DATA` when the date closes. An absent contact-change
field is invalid; it is different from an explicit `null`.

The grouping key is exactly `(business_date, payee_id)`. Supply globally
stable payee IDs: the application does not store a separate client account
identifier or verify that two occurrences of an ID describe the same
recipient.

## 5. End-to-end walkthrough

This example submits two requests for the same payee, routes them using their
combined amount, records a callback, and inspects the simulated payment and
audit history. Run it in PowerShell in a second terminal while the server is
running. Use an open business date and a fresh payee ID if reusing a database.

### Step 1: Submit a batch

```powershell
$base = 'http://127.0.0.1:8000'
$businessDate = '2026-12-22'
$body = @{
    business_date = $businessDate
    requests = @(
        @{
            payee_id = 'demo-payee-123'
            entered_by = 'entry-user'
            inputs = @{
                amount = '6000.00'
                payee_type = 'third_party'
                payee_age_days = 30
                days_since_contact_change = $null
                account_restricted = $false
                exploitation_concern = $false
                method = 'wire'
            }
        },
        @{
            payee_id = 'demo-payee-123'
            entered_by = 'entry-user'
            inputs = @{
                amount = '4000.00'
                payee_type = 'third_party'
                payee_age_days = 30
                days_since_contact_change = $null
                account_restricted = $false
                exploitation_concern = $false
                method = 'wire'
            }
        }
    )
} | ConvertTo-Json -Depth 6

$batch = Invoke-RestMethod -Method Post -Uri "$base/requests/batch" `
    -ContentType 'application/json' -Body $body
$batch
$firstId = $batch.request_ids[0]
$secondId = $batch.request_ids[1]
```

A successful submission returns HTTP `201` and an object such as
`{"request_ids":[1,2]}`. IDs depend on the database. Submission of a batch is
atomic: an invalid batch envelope or missing payee/entrant prevents the
entire batch from being inserted. Routing data is assessed later.

Each accepted request is inserted in `requests`, with an `entered` event in
`events`. It has no route or payment yet.

### Step 2: Inspect a request before closing

```powershell
Invoke-RestMethod "$base/requests/$firstId"
```

The response contains the original `submitted_inputs`, normalized `inputs`,
procedure version, and policy variant. Before closure, `route`, `reason`,
`combined_amount`, and `released_at` are `null`.

### Step 3: Close the business date

After **all** requests for the date have been submitted, a user closes it:

```powershell
Invoke-RestMethod -Method Post `
    -Uri "$base/business-dates/$businessDate/close" `
    -ContentType 'application/json' -Body '{"actor":"close-user"}'
```

The server freezes the date, groups requests by payee, evaluates routes, and
automatically creates simulated payments for straight-through groups in one
database transaction. A successful response has `status: closed`. A date
without requests cannot be closed; a closed date cannot be closed again or
accept more requests.

This is a batch cutoff, not real-time processing: even straight-through
requests wait until closure. The cutoff is important because later requests
could change the combined total and route.

### Step 4: Inspect the routing decision

```powershell
$request = Invoke-RestMethod "$base/requests/$firstId"
$request | Select-Object id, combined_amount, route, reason, released_by
Invoke-RestMethod "$base/requests/$firstId/payments"
```

The amount is `10000.00`, the route is `Callback`, and the reason is
`CBK-3P-WIRE`. The two request amounts are combined for the decision. The
payee is exactly 30 days old, so the “under 30” rule does not apply; a
third-party wire of at least $10,000 triggers the callback. The payments
array is empty while review is pending.

### Step 5: Record callback confirmation

Operations should call the phone number on file **before** the latest
contact change and confirm the payee and amount. The application does not
perform the call or verify the evidence. After confirmation:

```powershell
Invoke-RestMethod -Method Post -Uri "$base/requests/$firstId/review" `
    -ContentType 'application/json' `
    -Body '{"actor":"operations-user","role":"operations","outcome":"confirmed"}'
```

Reviewing either request reviews the entire payee/date group. The application
creates one simulated wire for `10000.00`, links both requests to it, and
records the releaser on both requests. It does not contact a bank.

### Step 6: Inspect payment and audit trail

```powershell
Invoke-RestMethod "$base/requests/$firstId/payments"
Invoke-RestMethod "$base/requests/$secondId/payments"
Invoke-RestMethod "$base/requests/$firstId/events"
```

Both payment lookups return the same payment ID, with `method: Wire`,
`amount: 10000.00`, and `status: simulated_sent`. The first request's event
actions are `entered`, `routed`, `confirmed`, and `released`, in that order.
The second request has its own corresponding event history.

## 6. Routing rules

The engine first checks that all seven inputs are valid; otherwise it returns
`Hold / HLD-DATA`. For valid inputs, it evaluates these rows in order and
stops at the first match:

| Priority | Condition | Route | Reason |
| --- | --- | --- | --- |
| 1 | Account restricted | Hold | `HLD-RESTRICT` |
| 2 | Exploitation concern | Hold | `HLD-EXPLOIT` |
| 3 | Combined amount at least $250,000 | Supervisor approval | `SUP-LARGE` |
| 4 | Combined amount at least $50,000, third party, payee age under 30 days | Supervisor approval | `SUP-NEWPAYEE` |
| 5 | Contact change 15 days ago or fewer | Callback | `CBK-CONTACT` |
| 6 | Combined amount at least $10,000, third party, wire | Callback | `CBK-3P-WIRE` |
| 7 | Otherwise | Straight through | `STP` |

“At least” and “15 days or fewer” include their boundaries; “under 30”
excludes 30. A `null` contact-change value does not match row 5. For
example, a $250,000 request with a contact change three days ago is
`SUP-LARGE`, not `CBK-CONTACT`.

### Split requests and differing facts

At closure, each request in a payee/date group is evaluated using the
**group's total amount** and that request's other routing facts. The engine
selects one decision for the entire group. If results differ, it chooses
according to the priority order `HLD-DATA`, `HLD-RESTRICT`, `HLD-EXPLOIT`,
`SUP-LARGE`, `SUP-NEWPAYEE`, `CBK-CONTACT`, `CBK-3P-WIRE`, then `STP`.

If a group has multiple requests and would otherwise be straight-through,
the policy variant changes the group to `Callback / CBK-SPLIT`. It does not
replace an existing callback reason or override supervisor approval or hold.
An invalid amount makes the total unknowable and holds the entire group as
`HLD-DATA`.

Once approved for release, amounts are combined into one simulated payment
**per method** within the group. For example, two ACH requests and one wire
request produce one ACH payment and one wire payment, both governed by the
same group review.

## 7. Review, escalation, and release

| Current route | Review body fields | Result |
| --- | --- | --- |
| Straight through | No review | Automatically released when the date closes. |
| Callback | `role: operations`, `outcome: confirmed` | Releases the group. |
| Callback | `role: operations`, `outcome: failed` or `unanswered` | Changes the group to `Hold / HLD-CALLBACK`; no payment is created. |
| Supervisor approval | `role: supervisor`, `outcome: approved` | Releases the group if the actor differs from every group's entrant. |
| Hold, except `HLD-DATA` | `role: compliance` or `legal`, `outcome: lifted` | Releases the group. |
| `HLD-DATA` | No supported review | Cannot be lifted through this application. |

Every review body also needs a nonempty `actor`. Roles are compared as
strings and are **not authenticated**. A hold lift releases the group directly;
the application does not resume a previous callback or supervisor route.
There is no correction endpoint for data holds. Correcting and resubmitting
requires an external operational process, and the original closed date cannot
accept a new request.

An operator can escalate a pending group with, for example:

```powershell
Invoke-RestMethod -Method Post -Uri "$base/requests/$firstId/escalate" `
    -ContentType 'application/json' `
    -Body '{"actor":"manager","route":"Supervisor approval"}'
```

Allowed stricter target routes are `Callback`, `Supervisor approval`, and
`Hold`; they use `CBK-MANUAL`, `SUP-MANUAL`, and `HLD-MANUAL`, respectively.
The order is Straight through < Callback < Supervisor approval < Hold.
Requests that are not routed yet, already released, or being lowered or
kept at the same route cannot be escalated. Straight-through requests are
released during closure, so there is normally no pending straight-through
window in which to escalate them.

## 8. API reference and errors

All POST bodies are JSON objects and require `Content-Length`. The maximum
body is 1 MiB. Successful responses are JSON.

| Method and path | Purpose |
| --- | --- |
| `GET /health` | Open the database and return health status. |
| `GET /requests` | List stored requests. |
| `GET /payments` | List simulated payments. |
| `POST /requests/batch` | Enter a batch; return request IDs. |
| `POST /business-dates/{YYYY-MM-DD}/close` | Close and process a business date. |
| `GET /requests/{id}` | Read one request. |
| `GET /requests/{id}/events` | Read that request's audit events. |
| `GET /requests/{id}/payments` | Read its linked simulated payments. |
| `POST /requests/{id}/review` | Record a review for its group. |
| `POST /requests/{id}/escalate` | Escalate its group. |

Common API errors include HTTP `400` for invalid request structure, invalid
state transitions, or insufficient claimed review role; `404` for an
unknown endpoint or request ID; and `500` for caught database or I/O errors.
These responses include an `error` field. A routing-data hold is not a
submission error: it is recorded as a routing result when the date closes.
Unexpected server exceptions are not guaranteed to return a structured JSON
error.

## 9. Backend and SQLite details

### Input processing and storage

`APIHandler` in [server.py](server.py) reads the JSON and maps public fields
to the internal routing format. In particular, `account_restricted` becomes
`account_restriction`, `payee_age_days` becomes `payee_age`, and lower-case
API payee/method values become the internal display values. Decimal JSON
numbers are parsed as `Decimal`; accepted numeric amounts are formatted to
two decimal places. The application uses integer cents to sum payments and
avoids binary floating-point arithmetic for submitted JSON decimal amounts.

The `requests.submitted_inputs` JSON preserves the public input structure;
decimal JSON numbers are stored as strings to preserve their value.
`requests.inputs` stores the normalized internal representation. When
comparing with an external rule engine, use the public field names from
`submitted_inputs` and account for these numeric strings.

### Tables

| Table | Contents and relationships |
| --- | --- |
| `requests` | One row per entered request: business date, payee, entrant, normalized and submitted inputs, procedure version, policy variant, combined amount, current route and reason, releaser and release time. |
| `events` | Per-request audit events with timestamp, actor, action, route and reason; `request_id` references `requests`. |
| `closed_dates` | One row per frozen business date and its closure timestamp. |
| `payments` | One simulated payment per `(business_date, payee_id, method)`, including amount, status and simulated send time. |
| `payment_requests` | Links each payment to its constituent requests; a request can be linked to at most one payment. |

There is an index on request business date and payee ID. Foreign keys are
enabled on the application's connections. Timestamps are UTC ISO-formatted
strings; amounts and JSON values are stored as text. On initialization,
older request tables are extended with `submitted_inputs` and
`policy_variant` if needed. Historical released requests are not converted
into payment rows by that migration.

### Transaction boundaries

Batch entry, date closure, escalation, and review each use a write transaction.
On an exception, their changes are rolled back. Date closure routes all
groups on that date and releases straight-through groups together. For a
successful group review, the review events, payment rows, links, release
fields, and release events are committed together.

This is a local simulation: a `simulated_sent` row is the result of release,
not confirmation from an external payment system. There is no provider
settlement status, retry processing, or reconciliation.

### Inspect SQLite directly

With the server running, this read-only Python command prints request and
payment information from the default database:

```powershell
@'
import sqlite3
db = sqlite3.connect("disbursements.sqlite")
try:
    for row in db.execute(
        "SELECT id, business_date, payee_id, combined_amount, route, reason, released_by "
        "FROM requests ORDER BY id"
    ):
        print("request:", row)
    for row in db.execute(
        "SELECT id, business_date, payee_id, method, amount, status FROM payments ORDER BY id"
    ):
        print("payment:", row)
finally:
    db.close()
'@ | python -
```

Use the database path passed to `--database` if it differs from the default.

## 10. Tests and comparison with a rules engine

Run the local tests:

```powershell
python -m unittest -v
```

The API tests exercise the 11 procedure examples, split routing, group
reviews, simulated payment links, invalid inputs, and exact decimal amounts.
Other tests exercise the routing function, persistence, audit events, and
database migration.

For comparison:

1. Submit equivalent facts using the seven public input names.
2. For split cases, group by the same business date and payee ID and use the
   combined amount; evaluate the application's split-callback variant as
   well as the procedure's decision table.
3. Close the date, then compare the request's `route` and `reason` with the
   other system. Also compare review and release outcomes where relevant.
4. Treat `CBK-SPLIT` as an intentional extension, not a reason code from the
   procedure. Missing input and mixed-fact group cases need explicit coverage.

This repository does not include the separate Fossils Studio adapter,
golden JSON runner, or GoRules model mentioned in the procedure. The local
tests are not a replacement for running that cross-system harness.

## 11. Operational limitations

* Payments, callbacks, and user identities are simulated or asserted by the
  caller; the server does not send money, place calls, or authenticate users.
* There are no account details, destination verification, provider
  integration, idempotency keys, or duplicate-submission protection.
  Retrying a batch can create additional requests.
* The server cannot determine whether all same-day requests have arrived;
  the caller controls the cutoff. Once closed, that date stays closed.
* SQLite records can be changed or deleted outside the application. The
  application does not enforce the procedure's seven-year retention,
  backups, access controls, or tamper resistance.
* The API is a reference implementation, not a production payment service.
