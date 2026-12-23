# Disbursement client system

A synthetic Python and SQLite application for comparing disbursement routing
with a rule engine. It simulates sending payments; it does not transfer money.
Use synthetic data only.

For the complete workflow, architecture, and data model, see the
[end-to-end guide](END_TO_END_GUIDE.md).

## Run

Requires Python 3 and Node.js 24 with npm. Build the Vue interface once:

```powershell
Set-Location frontend
npm ci
npm run build
Set-Location ..
python -m unittest -v
python server.py --database disbursements.sqlite
```

Open the interface at `http://127.0.0.1:8000`. The API listens at the same
address. Rebuild the frontend after changing its source. Use `--host` and
`--port` to change the address. It has no authentication or authorization:
do not expose it to untrusted networks or use it for real payments.

## Example

Submit a batch using PowerShell:

```powershell
$body = @{
    business_date = '2026-12-22'
    requests = @(
        @{
            payee_id = 'payee-123'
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
            payee_id = 'payee-123'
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
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/requests/batch -ContentType 'application/json' -Body $body

# Close only after all requests for that business date have been submitted.
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/business-dates/2026-12-22/close -ContentType 'application/json' -Body '{"actor":"closer"}'

# Substitute a request ID returned by the batch. One review covers the group.
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/requests/1/review -ContentType 'application/json' -Body '{"actor":"associate","role":"operations","outcome":"confirmed"}'
Invoke-RestMethod http://127.0.0.1:8000/requests/1/payments
```

The example produces one simulated wire for `10000.00`. Both requests are
linked to it, and both are routed as `Callback / CBK-3P-WIRE`.

## API

All request bodies are JSON objects; errors return JSON with an `error` field.
Batch entry is atomic. The request size limit is 1 MiB.

| Method and path | Purpose |
| --- | --- |
| `GET /health` | Check the server and database can be opened |
| `POST /requests/batch` | Enter a nonempty `requests` array for one `business_date` |
| `POST /business-dates/{date}/close` | Freeze and route the date; body: `{"actor":"..."}` |
| `GET /requests` | List requests and their routing state |
| `GET /requests/{id}` | View inputs, route, reason and release details |
| `GET /requests/{id}/events` | View the request's audit history |
| `GET /requests/{id}/payments` | View simulated payments containing the request |
| `GET /payments` | List simulated payments |
| `POST /requests/{id}/review` | Review the request's entire payee/date group |
| `POST /requests/{id}/escalate` | Raise the group's route; body: `{"actor":"...","route":"Hold"}` |

Each entry requires `payee_id`, `entered_by` and an `inputs` object. The
seven routing inputs are:

| Field | Values |
| --- | --- |
| `amount` | Positive USD amount, as a string with exactly two decimal places or a JSON number with no fractional cents |
| `payee_type` | `first_party`, `third_party` |
| `payee_age_days` | Nonnegative integer calendar days |
| `days_since_contact_change` | Nonnegative integer calendar days, or explicit `null` for no change |
| `account_restricted` | Boolean |
| `exploitation_concern` | Boolean |
| `method` | `wire`, `ach`, `check` |

Missing or unreadable routing inputs are held as `HLD-DATA`, not guessed.
Amounts are calculated in whole cents. Decimal JSON numbers are stored as
strings in `submitted_inputs` to preserve their value without binary rounding.
Provide days measured from the event date to the business date; the API does
not calculate days from dates. Use a stable, globally unique payee ID, and
submit only in-scope outgoing cash disbursements.

## Routing and review

The decision table is based on procedure `DISB-ROUTE-001`, `0.1 (draft)`.
In addition, this application uses the agreed `split-callback-v1` variant:
two or more requests to the same payee on the same business date require at
least Callback (`CBK-SPLIT` if no other rule applies). This extra rule is not
in the procedure's decision table.

All requests for the same payee and date use their combined amount. Each
request's remaining facts are evaluated, and the strictest resulting route
applies to the whole group. Restriction, exploitation, data holds and
supervisor decisions therefore cannot be downgraded to a callback. An invalid
amount holds the group because the combined amount is unknown. A review or
manual escalation applies to the whole group. A supervisor must not be the
entrant of any request in the group.

Closing a date routes every group atomically and automatically releases
straight-through groups. Other groups wait for review. Once released, the
application creates one `simulated_sent` payment per method, with amounts
combined across that method's requests. Different methods therefore produce
separate simulated payments. A closed date rejects further submissions. This
batch cutoff is necessary for the demo to know all same-day requests; it
differs from real-time straight-through processing.

Review bodies require `actor`, `role` and `outcome`:

* Callback: `operations` / `confirmed`, `failed`, or `unanswered`. Failure
  and no answer create `HLD-CALLBACK`; confirmation releases the group.
* Supervisor approval: `supervisor` / `approved`.
* Hold: `compliance` or `legal` / `lifted`.

The caller is responsible for making the callback to the number on file
before the latest contact change and confirming the payee and amount. A data
hold cannot be lifted in this sample; correction and resubmission require an
external operational process. A pending group can be raised, never lowered,
using `Callback`, `Supervisor approval`, or `Hold` as the escalation route.

## Persistence and limitations

SQLite stores requests, original and normalized inputs, procedure version,
policy variant, combined amounts, audit events, simulated payments and
payment-to-request links. Existing databases receive additive columns on
startup; already released historical requests are not backfilled as payments.
Keep the database and backups for seven years if required: this sample does
not enforce retention or protect against external alteration or deletion.

The API trusts actor and role strings, does not verify callback evidence, has
no payment provider or account details, and has no retry/idempotency mechanism
for batch submissions. A client retry can create duplicate requests. It is not
a production payment service. The separate Fossils Studio adapter, golden
runner and GoRules model are not provided here.
