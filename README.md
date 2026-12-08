# partner-api-kit

Handing a partner your data is easy on the first day. The trouble comes months later, when an internal column rename breaks their parser or a leaked shared key cannot be revoked without cutting off everyone else. partner-api-kit is a reference implementation of an API that a product exposes to an outside partner, or to another team, so their systems can read its data and write some back.

It covers the parts that tend to break after the first demo: a public schema kept apart from the internal tables, a key per consumer that can be rotated and revoked, signed webhooks sent from an outbox, idempotent writes, a CI check for breaking changes, and a handoff doc generated from the running app.

The example is a field-service company (sites, technicians, work orders) whose work orders are read and updated by a partner's scheduling system. It uses Python 3.11, FastAPI, SQLAlchemy and SQLite. The queries avoid SQLite-only features so the same code can point at Postgres, but only SQLite is tested.

## The problem

The quickest way to give a partner data is to hand them what the app already has: the JSON its database produces, one shared API key, and a doc someone wrote from memory. That works on the first day. Over the following months, these things go wrong:

- **Internal renames reach the partner.** A column is renamed for internal reasons and the partner's parser stops working, because the internal shape was the public shape.
- **Ids change.** Records keyed by row id get new ids when they are re-created or moved between databases, and the partner's stored references point at nothing.
- **Units and nulls are guesswork.** Is `duration: 90` in seconds or minutes? Does `0` mean "no estimate" or "zero minutes"? Is `2026-03-02 14:00` in UTC or the site's local time?
- **One key for everyone.** When one partner's key leaks or a contract ends, the key cannot be revoked without breaking every other caller, and the logs cannot say who sent what.
- **It fails open.** The secret used to check keys comes from an environment variable. On the day it is missing, the auth check passes everything, or the app crashes in a way that looks like an outage.
- **Webhooks get lost or doubled.** The event is sent after the database commit, so a crash between the two loses it. A retry after a timeout sends it twice and the receiver applies it twice.
- **Retried writes run twice.** The partner's POST times out, they retry, and the status change is recorded two times.
- **The handoff doc goes stale.** It was written once with samples typed by hand, and the first rename made them wrong.

## The design

```
  partner systems                          this app
 +----------------+   HTTPS + key    +-------------------------------------------+
 | scheduling     | ---------------> | auth: key -> consumer, scopes, rate limit |
 | system         |                  |   503 for everyone if not configured      |
 |                | <--------------- | /v1 read models <- mapping.py <- tables   |
 |  local copy    |  cursor pages    |   public ids, units, nulls, UTC, cursors  |
 |  + cursor      |                  |                                           |
 |                | --- POST ------> | idempotency key -> stored response        |
 |                |                  |   change + outbox row in one transaction  |
 |  webhook       | <--- signed ---- | dispatcher: retries, backoff, dead letter |
 |  receiver      |      POST        |   same event id on every retry            |
 +----------------+                  +-------------------------------------------+
                                       openapi/v1.json, contracts/ and
                                       docs/HANDOFF.md come from this app
                                       and are checked in CI
```

### 1. Public read models, separate from the tables

`src/partner_api_kit/public/v1.py` defines what partners see. `src/partner_api_kit/db.py` defines the tables. `src/partner_api_kit/mapping.py` is the only module that knows both. The internal schema has the kind of oddities a real one collects: states stored as codes (`NEW`, `SCHED`, `WIP`), priority as a number from 1 to 3, and duration in seconds where legacy rows use `0` for "no estimate". The public schema follows these rules:

- **Stable ids.** Every record has a random `public_id` such as `wo_4mnpzx45hy43kwjr` in its own column. Row ids never leave the app.
- **Units in the name.** Durations are published as `estimated_duration_minutes`, converted from seconds in `mapping.duration_minutes`.
- **One meaning for null.** Each nullable field says in its description what null means (`technician_id: null` means nobody is assigned). The legacy `0` is published as `null`, and the schema sets `minimum: 1`, so `0` is never sent.
- **Times in UTC.** Every time is ISO 8601 with a `Z` suffix and milliseconds. Times sent to the API must carry a zone: `updated_since=2026-03-02T13:00:00` gets a 400 that says why, and a body time without a zone gets a 422.
- **Cursor pagination and incremental sync.** `GET /v1/work_orders` returns rows in `(updated_at, public_id)` order. The cursor holds the last row's position, so rows that share a timestamp are split across pages by id and none is skipped. The last `next_cursor` of a sync is the partner's resume point: passing it later returns only what changed since. `updated_since` starts a sync from a point in time instead.

A sync cursor is only safe if no write can commit behind it. A writer that reads the clock, waits for a lock, and commits after a reader has paged past its timestamp is never seen by that reader. `service.begin_change` prevents this. Every write first updates a single `change_clock` row, which takes the write lock on SQLite and a row lock on Postgres, and only then reads the time, so writers commit in timestamp order. The stamp is also forced to be later than the previous one, which keeps it increasing if the system clock steps back.

`test_no_record_is_missed_while_another_thread_keeps_updating` in `tests/test_pagination.py` pages through 150 work orders, 7 at a time, while four threads update random rows, and then checks that the partner's copy equals the database. When `begin_change` was changed to read the clock before taking the lock (plus a 1 ms pause), the test failed in 3 of 3 runs: the partner was left holding old priorities for rows whose last update had committed behind its cursor.

**An internal rename that partners never saw.** After the contract, spec and handoff doc in this repo were recorded, the work order's `tech_id` column was renamed to `assigned_technician_id`, and its relationship from `technician` to `assignee`. The change touched the model, the two internal writers, and one line of `mapping.py`:

```diff
-        technician_id=row.technician.public_id if row.technician else None,
+        technician_id=row.assignee.public_id if row.assignee else None,
```

`openapi/v1.json`, `docs/HANDOFF.md` and `contracts/acme_scheduling.json` were then regenerated and came out byte for byte the same (`shasum -c` passed for all three), and every test passed. `tests/test_openapi.py` also fails if an internal name such as `tech_id`, `est_duration_s` or `"SCHED"` shows up in the spec.

### 2. A key per consumer that fails closed

Code: `src/partner_api_kit/keys.py`, `src/partner_api_kit/ratelimit.py`, and `require()` in `src/partner_api_kit/app.py`.

- **Format.** Keys look like `pak_<16-character key id>_<secret>`. The key id is public and indexed, and logs, rotation and revocation refer to it. The secret is 32 random bytes and is shown once.
- **Storage.** Only `HMAC-SHA256(pepper, secret)` is stored. The pepper comes from `PAK_KEY_PEPPER`, outside the database, so a copy of the database alone cannot confirm a guessed key. Slow password hashes such as argon2 exist for secrets that people choose, which can be guessed from a list. A 256-bit random secret cannot be enumerated, and a slow hash would add tens of milliseconds to every request, so a keyed fast hash is the usual choice for API keys.
- **Constant-time compare.** Secrets are compared with `hmac.compare_digest`. An unknown key id still costs one hash and one compare against a dummy value, so timing does not reveal which ids exist.
- **Scopes.** The scopes are `read:work_orders`, `read:sites` and `write:status`. A valid key without the scope gets 403 `insufficient_scope`.
- **Rate limit per key.** Each key has its own token bucket. Responses carry `RateLimit-Limit` and `RateLimit-Remaining` headers, and a 429 also carries `Retry-After`.
- **Last used.** The last-used time is written at most once a minute per key, so tracking it costs one write per key per minute instead of one per request.
- **Rotation with overlap.** `rotate` issues a new key with the same consumer, scopes and limit, and sets the old key to expire after the overlap (24 hours by default). Both work until then. Rotating again never extends the old key's life.
- **Revoke.** Revocation takes effect on the next request. Every request reads the key row, so there is no cache to wait out.
- **Fail closed.** The default mode is production. In production, a missing `PAK_DATABASE_URL`, a missing or short `PAK_KEY_PEPPER`, or the development pepper means every partner request gets 503 `service_misconfigured`, and `/healthz` returns 503 with the list of problems (never the values). If the key table cannot be read, the request gets 503 `key_store_unavailable`, never 401 or 200. A changed pepper makes every key fail with 401, so it cannot let a request through.

From a run of the server in production mode, first configured and then with `PAK_KEY_PEPPER` unset:

```
$ partner-api-kit keys revoke pak_qbm1zcnpts3gxfdg
pak_qbm1zcnpts3gxfdg revoked
$ curl -H "Authorization: Bearer $TOKEN" localhost:18765/v1/work_orders
{"error":{"code":"invalid_api_key","message":"The key is unknown, malformed, revoked or past its rotation window.","request_id":"req_b2w3w9q35gvw"}}

$ curl localhost:18766/healthz
{"status":"unavailable","problems":["PAK_KEY_PEPPER is not set"]}
$ curl -H "Authorization: Bearer $TOKEN" localhost:18766/v1/work_orders
{"error":{"code":"service_misconfigured","message":"The API is not configured safely, so it refuses all partner requests.","request_id":"req_mvsqa6q85am8"}}
```

### 3. Signed webhooks from an outbox

Code: `src/partner_api_kit/webhooks.py`.

A change and its outbox rows are written in one transaction (`service._emit_work_order`), so a crash cannot keep one and lose the other. The dispatcher sends rows that are due, marks a 2xx as delivered, and schedules a retry for anything else, including network errors and timeouts. After `max_attempts` (8 by default) the row is marked `dead`, and `partner-api-kit outbox redrive EVENT_ID` puts it back in the queue. Before sending, the dispatcher moves the row's due time forward by a lease, so a second dispatcher skips it, and the rows of a dispatcher that crashed come back when the lease runs out.

The delay before attempt `n + 1` is random between `d / 2` and `d`, where `d = min(cap, base * 2^(n-1))`, `base` is 10 seconds and `cap` is 1 hour. Each attempt's range starts where the previous one ends, so delays never get shorter from one attempt to the next until the cap, and receivers that failed together are not all retried at the same moment.

Each delivery carries two headers:

```
Webhook-Event-Id: evt_4h15g5e4g7x0nth8
Webhook-Signature: t=1772546760,v1=7cb38efbbae2bc3ef6487b16253ad605a4843db42c8e2e254d83f00285493c16
```

`v1` is HMAC-SHA256 over `"<t>."` followed by the raw body, keyed with the endpoint's secret. Receivers reject a `t` more than 300 seconds away from their own clock (`webhooks.DEFAULT_TOLERANCE`; a test checks that both receiver snippets and the handoff doc use the same number). The timestamp is taken at each attempt, so a retry sent an hour later still verifies, while a captured request replayed later does not. Delivery is at least once, so the event id stays the same on every retry and receivers dedupe on it. Receiver code with no dependencies is in `examples/receivers/verify_webhook.py` and `examples/receivers/verify_webhook.js`, and the tests run both against the Python signer.

### 4. Idempotent writes

Code: `src/partner_api_kit/idempotency.py`.

`POST /v1/work_orders/{id}/status_updates` requires an `Idempotency-Key` header. The key is stored per consumer with a hash of the method, path and body, and the successful response is stored in the same transaction as the change it made.

| Request | Result |
|---|---|
| New key | Runs, stores the response, returns 201 |
| Same key, same body | The stored response with `Idempotent-Replayed: true`; nothing is written |
| Same key, different body or path | 409 `idempotency_key_reused` |
| No key | 400 `idempotency_key_required` |
| Same key after 24 hours | Runs as a new request, with any body |

The body is hashed after validation, so `"2026-03-03T14:04:30Z"` and `"2026-03-03T14:04:30.000+00:00"` count as the same request. When two requests arrive with the same key at once, the second insert waits on the unique index until the first commits, then fails, and the second request returns the stored response. `test_concurrent_requests_with_one_key_run_once` sends 8 at once and checks for one write, one fresh 201 and seven replays. Error responses are not stored and their transaction is rolled back, so a retry after an error runs again. A key is remembered for 24 hours (`Settings.idempotency_ttl_hours`). An older record is deleted in the same transaction that inserts its replacement, so requests that reuse an expired key at the same moment still run once; `test_concurrent_reuse_of_an_expired_key_runs_once` checks this with 6 threads.

### 5. Change safety in CI

**The spec is checked in.** `openapi/v1.json` is generated from the app. `partner-api-kit openapi --check` and `tests/test_openapi.py` fail if the code no longer matches it, so every API change shows up as a diff in review.

**A breaking-change differ.** `src/partner_api_kit/compat.py` resolves `$ref`, `anyOf` and `allOf`, then compares the two specs in the direction that matters to a client. Responses must promise no more than before: a removed field, a field that became optional or nullable, or a changed type or format is breaking. Requests must accept everything they accepted before: a new required field or parameter, an optional one made required, a narrowed type, a removed enum value, or a removed field on a schema that rejects unknown fields is breaking. A new enum value in a response is a warning, since strict clients may reject it. New endpoints, new response fields and new optional request fields pass. CI runs it against every snapshot in `openapi/releases/` and, on pull requests, against the base branch's spec.

Between the 1.0.0 snapshot (the spec before the sites endpoint was added) and the current spec:

```
$ partner-api-kit diff openapi/releases/1.0.0.json openapi/v1.json
[safe] operation_added: GET /v1/sites/{site_id}
0 breaking, 0 warnings, 1 safe
```

On a proposed change that renames `estimated_duration_minutes` to `estimated_duration_seconds`, adds a nullable `access_notes`, and makes `note` required:

```
[breaking] response_property_removed: GET /v1/work_orders response 200: data[].estimated_duration_minutes
[breaking] response_property_removed: GET /v1/work_orders/{work_order_id} response 200: estimated_duration_minutes
[breaking] request_property_became_required: POST /v1/work_orders/{work_order_id}/status_updates request body: note
[safe] response_property_added: GET /v1/work_orders response 200: data[].access_notes
[safe] response_property_added: GET /v1/work_orders response 200: data[].estimated_duration_seconds
[safe] response_property_added: GET /v1/work_orders/{work_order_id} response 200: access_notes
[safe] response_property_added: GET /v1/work_orders/{work_order_id} response 200: estimated_duration_seconds
3 breaking, 0 warnings, 4 safe
```

The exit code is 1 when anything is breaking.

**Consumer contract tests.** `contracts/acme_scheduling.json` holds the fake partner's traffic (8 requests), recorded by `scripts/record_contracts.py`. `tests/test_contracts.py` replays it against a fresh app. Every recorded field must still be there with the same type and value, and new fields are allowed. `next_cursor` and `request_id` are compared by type only, and recorded cursors are sent back as recorded, so a cursor format change that breaks stored cursors fails the test. Steps that change server state between requests are recorded by name (`{"given": "visit day"}`) and replayed from `PROVIDER_STATES` in `demo.py`. Comparing values catches changes of meaning that the schema differ cannot see: `test_a_semantic_change_fails_the_contract` makes the API publish seconds in `estimated_duration_minutes`, and the replay reports `estimated_duration_minutes: 10800, recorded 180`.

### 6. A handoff doc generated from the app

`partner-api-kit handoff` starts a demo instance (fixed clock, seeded ids, in-memory SQLite), runs a scripted session against it over HTTP, and writes `docs/HANDOFF.md`. The doc covers the versioning policy, keys, scopes and rotation, field tables built from the pydantic models (type and what null means), cursor sync, idempotent writes, webhook headers, the retry schedule, a captured signed delivery, both receiver snippets (included from `examples/receivers/`), rate limits, the error table built from `errors.ERRORS`, and the changelog from `changelog.py`.

No sample is typed by hand. `tests/test_handoff.py` parses the generated markdown, sends each request exactly as the doc shows it to another fresh instance, and fails if a status code, a shown header or a response body differs. It also checks that the captured delivery verifies with the secret printed in the doc, that every error code appears, and that the checked-in file equals a fresh run. CI runs `partner-api-kit handoff --check`.

### 7. A fake partner

`examples/fake_partner/client.py` is what a partner's integration might look like, using only the public API and the receiver snippet. It keeps a local copy and pulls with its stored cursor. When a webhook and a sync page race, it keeps the copy with the newer `updated_at`. It drops duplicate events by id, answers 400 to bad signatures, and retries status updates with the same idempotency key.

```
$ python -m examples.fake_partner.scenario
sync: 5 records in 3 pages
sync: 1 records in 1 pages
sync: 1 records in 1 pages
local copy: 5 work orders
```

`tests/test_end_to_end.py` runs the partner against the API with webhooks sent over real HTTP to a receiver on `127.0.0.1`. The first delivery gets a 503 and goes out again on the next dispatcher run 10 seconds later. A partner write comes back as an event, a duplicate delivery is ignored, and a forged one gets a 400. At the end, the partner's copy equals what the API returns.

## Quick start

You need Python 3.11 or newer. Node 18 or newer is optional and only used by the JavaScript receiver test.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev,serve]"
```

Run it against a local SQLite file in production mode:

```bash
export PAK_DATABASE_URL=sqlite:///partner_api.db
export PAK_KEY_PEPPER="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

partner-api-kit init-db
partner-api-kit keys create --consumer acme-scheduling --scopes read:work_orders,write:status
partner-api-kit webhooks add --consumer acme-scheduling --url https://partner.example/hooks
partner-api-kit serve --port 8000
partner-api-kit outbox dispatch --loop      # in another shell
```

Keep the pepper in a secret store. If it changes, every key issued so far stops working.

`PAK_ENV=development` allows a missing pepper (a fixed development pepper is used) and a default `partner_api_dev.db`. Any other value, or none, means production.

Other commands:

```bash
partner-api-kit keys rotate pak_... --overlap-hours 24
partner-api-kit keys revoke pak_...
partner-api-kit keys list
partner-api-kit outbox dead                 # dead-lettered events
partner-api-kit outbox redrive evt_...
partner-api-kit openapi --write             # regenerate openapi/v1.json
partner-api-kit openapi --check
partner-api-kit diff OLD.json NEW.json      # exit 1 on a breaking change
partner-api-kit handoff                     # regenerate docs/HANDOFF.md
python scripts/record_contracts.py          # re-record the partner contract
```

### Endpoints

| Method and path | Scope | Notes |
|---|---|---|
| `GET /v1/work_orders` | `read:work_orders` | `cursor`, `updated_since`, `limit` (1 to 200, default 50) |
| `GET /v1/work_orders/{id}` | `read:work_orders` | |
| `GET /v1/sites/{id}` | `read:sites` | Added in 1.1.0 |
| `POST /v1/work_orders/{id}/status_updates` | `write:status` | Needs `Idempotency-Key`; emits `work_order.updated` |
| `GET /healthz` | none | 503 with the list of problems when misconfigured |

Every error has the shape `{"error": {"code", "message", "request_id"}}`, and every response has a `Request-Id` header. The full error table is in `docs/HANDOFF.md`.

## Running the tests

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/pytest
.venv/bin/partner-api-kit openapi --check
.venv/bin/partner-api-kit handoff --check
```

There are 103 tests. On an Apple M4 laptop the suite took between 9 and 18 seconds in the last runs. The only network traffic is the end-to-end test's webhook server on `127.0.0.1`. The Node receiver test is skipped when `node` is not installed.

| File | Covers |
|---|---|
| `test_keys.py` | hashing with the pepper, verify, constant-time compare, scopes, rotation overlap, revoke, rate limit and refill, last used |
| `test_fail_closed.py` | 503 on every partner route for each missing or weak setting, an unreadable key store, a changed pepper |
| `test_pagination.py` | shared timestamps at page boundaries, `updated_since`, cursor errors, increasing stamps, sync during concurrent writes |
| `test_webhooks.py` | signing, the replay window, both receiver snippets, the outbox transaction, backoff with a fake clock, dead letter and redrive, the claim lease |
| `test_idempotency.py` | replay, 409 on reuse, missing key, keys per consumer, errors not stored, expiry after 24 hours, concurrent requests with one key |
| `test_compat.py` | each breaking and safe rule, the release history, CLI exit codes |
| `test_contracts.py` | recorded partner traffic, a dropped field, a change of units |
| `test_handoff.py` | doc samples equal live responses, the doc is current, the delivery verifies |
| `test_end_to_end.py` | the fake partner with webhooks over HTTP |

CI (`.github/workflows/ci.yml`) runs ruff and pytest on Python 3.11 and 3.12, then the spec check, the handoff check, and the differ against every release and against the base branch.

## Limitations

- **Rate limits are per process.** The token buckets live in memory, so with several app processes the effective limit is the configured one times the number of processes. A shared store such as Redis fixes that.
- **One write at a time.** `begin_change` serializes every write on one row. That is what makes the sync cursor safe, and it also caps write throughput. A busier system would use a sequence per table, or on Postgres read only up to the oldest open transaction.
- **Webhook secrets are stored in plain text**, because the dispatcher needs them to sign. A real deployment should encrypt them at rest or keep them in a secret manager. Endpoint URLs are not checked for HTTPS or private addresses.
- **No cleanup.** Delivered outbox rows and status updates stay until someone deletes them. An expired idempotency record is ignored and replaced when its key is reused, but a key that is never reused leaves its row in the table.
- **No deletes in the sync.** A deleted work order would drop out of the list without the partner hearing about it. Systems that sync usually avoid hard deletes or publish a tombstone (`deleted_at`) that the sync returns like any other change.
- **The differ covers what this API uses**: JSON bodies, path, query and header parameters, `$ref`, `anyOf`, `oneOf`, `allOf`, enums and formats. It does not compare numeric bounds, string patterns, discriminators or security schemes. [oasdiff](https://github.com/oasdiff/oasdiff) has far more rules, if you can run a Go binary in CI.
- **Admin access is through the command line only.** There is no admin API, and no audit log of key and webhook changes.

## Layout

```
src/partner_api_kit/
  public/v1.py          the public schema
  db.py                 internal tables
  mapping.py            internal rows -> public models
  service.py            writes: change clock, status transitions, outbox events
  pagination.py         (updated_at, public_id) cursors
  keys.py, ratelimit.py per-consumer keys and limits
  idempotency.py        idempotency keys
  webhooks.py           signing, outbox, dispatcher, redrive
  errors.py             every error code, used by the app and the doc
  app.py                FastAPI app, auth dependency, error handlers
  compat.py             OpenAPI breaking-change differ
  contracts.py          record and replay partner traffic
  handoff.py            handoff doc generator
  demo.py               deterministic demo data and provider states
  spec.py, changelog.py, config.py, clock.py, ids.py, cli.py
openapi/v1.json         generated spec, checked in
openapi/releases/       specs as released
contracts/              recorded partner traffic
docs/HANDOFF.md         generated handoff doc
examples/fake_partner/  a partner integration and its scripted day
examples/receivers/     webhook verification in Python and Node
scripts/record_contracts.py
tests/
```

## License

MIT. See [LICENSE](LICENSE).
