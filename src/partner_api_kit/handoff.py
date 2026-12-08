"""Generate the partner handoff doc from the running app.

Nothing in the samples is typed by hand. ``SCENARIO`` drives a fresh demo instance with an
HTTP client and records each request and response; the doc prints exactly what came
back. ``tests/test_handoff.py`` parses the generated doc, replays its requests against
another fresh instance, and fails if any response differs, so the doc cannot drift from
the code.
"""

from __future__ import annotations

import http
import json
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message="Using `httpx` with")
    from fastapi.testclient import TestClient

from partner_api_kit.app import API_TITLE, API_VERSION
from partner_api_kit.changelog import CHANGELOG
from partner_api_kit.demo import PROVIDER_STATES, Demo, build_demo
from partner_api_kit.errors import ERRORS
from partner_api_kit.keys import SCOPES
from partner_api_kit.public.v1 import SiteV1, WorkOrderV1
from partner_api_kit.webhooks import DEFAULT_TOLERANCE, Dispatcher

KEY_PLACEHOLDERS = {"partner": "$PARTNER_API_KEY", "reporting": "$REPORTING_API_KEY"}
SHOWN_RESPONSE_HEADERS = ("Idempotent-Replayed", "Retry-After", "WWW-Authenticate")
RECEIVERS = Path(__file__).resolve().parents[2] / "examples" / "receivers"


@dataclass
class Sample:
    name: str
    method: str
    url: str
    request_headers: dict[str, str]
    body: Any
    status: int
    response_headers: dict[str, str]
    response: Any


@dataclass
class Run:
    demo: Demo
    client: TestClient
    samples: dict[str, Sample] = field(default_factory=dict)
    deliveries: list[dict] = field(default_factory=list)

    def token(self, who: str) -> str:
        return {"partner": self.demo.partner_key.token, "reporting": self.demo.readonly_key.token}[
            who
        ]


def send(run: Run, request: dict) -> httpx.Response:
    """Send a request described the way the doc shows it."""
    headers = dict(request.get("headers", {}))
    auth = headers.get("Authorization", "")
    for who, placeholder in KEY_PLACEHOLDERS.items():
        auth = auth.replace(placeholder, run.token(who))
    if auth:
        headers["Authorization"] = auth
    kwargs: dict = {"headers": headers}
    if request.get("body") is not None:
        kwargs["json"] = request["body"]
    return run.client.request(request["method"], request["url"], **kwargs)


def _capture(run: Run, name: str, request: dict) -> None:
    response = send(run, request)
    shown = {h: response.headers[h] for h in SHOWN_RESPONSE_HEADERS if h in response.headers}
    run.samples[name] = Sample(
        name=name,
        method=request["method"],
        url=request["url"],
        request_headers=request.get("headers", {}),
        body=request.get("body"),
        status=response.status_code,
        response_headers=shown,
        response=response.json(),
    )


def _auth(who: str = "partner") -> dict:
    return {"Authorization": f"Bearer {KEY_PLACEHOLDERS[who]}"}


# Each step is ("sample", name, build_request) or ("do", description, action).
Step = tuple[str, str, Callable[[Run], Any]]


def _cursor(run: Run, name: str) -> str:
    return run.samples[name].response["next_cursor"]


def _reassign(run: Run) -> None:
    PROVIDER_STATES["cooler job reassigned"](run.demo)


def _to_visit_day(run: Run) -> None:
    PROVIDER_STATES["visit day"](run.demo)


def _dispatch(run: Run) -> None:
    def transport(url: str, headers: dict[str, str], body: bytes) -> int:
        run.deliveries.append({"url": url, "headers": headers, "body": body.decode()})
        return 200

    Dispatcher(run.demo.ctx.sessions, run.demo.clock, transport).run_once()


def _status_body(status: str, occurred_at: str, note: str | None = None) -> dict:
    body = {"status": status, "occurred_at": occurred_at}
    if note is not None:
        body["note"] = note
    return body


SCENARIO: list[Step] = [
    ("sample", "no_key", lambda r: {"method": "GET", "url": "/v1/work_orders"}),
    (
        "sample",
        "first_page",
        lambda r: {"method": "GET", "url": "/v1/work_orders?limit=2", "headers": _auth()},
    ),
    (
        "sample",
        "next_page",
        lambda r: {
            "method": "GET",
            "url": f"/v1/work_orders?limit=2&cursor={_cursor(r, 'first_page')}",
            "headers": _auth(),
        },
    ),
    (
        "sample",
        "last_page",
        lambda r: {
            "method": "GET",
            "url": f"/v1/work_orders?limit=2&cursor={_cursor(r, 'next_page')}",
            "headers": _auth(),
        },
    ),
    ("do", "20 minutes later, a dispatcher assigns the cooler job", _reassign),
    (
        "sample",
        "incremental",
        lambda r: {
            "method": "GET",
            "url": f"/v1/work_orders?limit=2&cursor={_cursor(r, 'last_page')}",
            "headers": _auth(),
        },
    ),
    (
        "sample",
        "get_work_order",
        lambda r: {
            "method": "GET",
            "url": f"/v1/work_orders/{r.demo.work_order_ids[0]}",
            "headers": _auth(),
        },
    ),
    (
        "sample",
        "get_site",
        lambda r: {"method": "GET", "url": f"/v1/sites/{r.demo.site_ids[0]}", "headers": _auth()},
    ),
    (
        "sample",
        "naive_time",
        lambda r: {
            "method": "GET",
            "url": "/v1/work_orders?updated_since=2026-03-02T13:00:00",
            "headers": _auth(),
        },
    ),
    ("do", "the technician starts the job the next day", _to_visit_day),
    (
        "sample",
        "post_status",
        lambda r: {
            "method": "POST",
            "url": f"/v1/work_orders/{r.demo.work_order_ids[0]}/status_updates",
            "headers": {**_auth(), "Idempotency-Key": "c0a4e1d2-5b7f-4e0a-9d3c-1f2e3a4b5c6d"},
            "body": _status_body("in_progress", "2026-03-03T14:04:30Z", "On site, roof access ok."),
        },
    ),
    (
        "sample",
        "post_status_retry",
        lambda r: {
            "method": "POST",
            "url": f"/v1/work_orders/{r.demo.work_order_ids[0]}/status_updates",
            "headers": {**_auth(), "Idempotency-Key": "c0a4e1d2-5b7f-4e0a-9d3c-1f2e3a4b5c6d"},
            "body": _status_body("in_progress", "2026-03-03T14:04:30Z", "On site, roof access ok."),
        },
    ),
    (
        "sample",
        "post_status_key_reused",
        lambda r: {
            "method": "POST",
            "url": f"/v1/work_orders/{r.demo.work_order_ids[0]}/status_updates",
            "headers": {**_auth(), "Idempotency-Key": "c0a4e1d2-5b7f-4e0a-9d3c-1f2e3a4b5c6d"},
            "body": _status_body("completed", "2026-03-03T16:40:00Z"),
        },
    ),
    (
        "sample",
        "post_bad_transition",
        lambda r: {
            "method": "POST",
            "url": f"/v1/work_orders/{r.demo.work_order_ids[3]}/status_updates",
            "headers": {**_auth(), "Idempotency-Key": "7d9e2b14-0c3a-4f6e-8b5d-2a1c9e8f7d60"},
            "body": _status_body("completed", "2026-03-03T14:05:00Z"),
        },
    ),
    (
        "sample",
        "wrong_scope",
        lambda r: {
            "method": "GET",
            "url": f"/v1/sites/{r.demo.site_ids[0]}",
            "headers": _auth("reporting"),
        },
    ),
    ("do", "the webhook dispatcher runs", _dispatch),
]


def run_scenario(
    demo: Demo | None = None,
    requests: dict[str, dict] | None = None,
    on_sample: Callable[[str, httpx.Response], None] | None = None,
) -> Run:
    """Run SCENARIO on a fresh demo. ``requests`` overrides the request sent for a sample."""
    demo = demo or build_demo()
    run = Run(demo=demo, client=TestClient(demo.app, raise_server_exceptions=False))
    for kind, name, fn in SCENARIO:
        if kind == "do":
            fn(run)
        else:
            request = (requests or {}).get(name) or fn(run)
            _capture(run, name, request)
    return run


# Rendering ---------------------------------------------------------------------------


def _json(value: Any) -> str:
    return json.dumps(value, indent=2)


def render_sample(sample: Sample) -> str:
    lines = [f"<!-- sample:{sample.name} -->", "", "```http", f"{sample.method} {sample.url}"]
    headers = dict(sample.request_headers)
    if sample.body is not None:
        headers["Content-Type"] = "application/json"
    lines += [f"{k}: {v}" for k, v in headers.items()]
    if sample.body is not None:
        lines += ["", _json(sample.body)]
    lines += ["```", ""]
    phrase = http.HTTPStatus(sample.status).phrase
    lines.append(f"Response: `{sample.status} {phrase}`")
    lines.append("")
    if sample.response_headers:
        lines.append("```http")
        lines += [f"{k}: {v}" for k, v in sample.response_headers.items()]
        lines.append("```")
        lines.append("")
    lines += ["```json", _json(sample.response), "```", "", f"<!-- /sample:{sample.name} -->"]
    return "\n".join(lines)


def _field_rows(model) -> list[str]:
    schema = model.model_json_schema(mode="serialization")
    required = set(schema.get("required", []))
    rows = ["| Field | Type | Notes |", "|---|---|---|"]
    for name, prop in schema["properties"].items():
        kind = _type_label(prop, schema)
        rows.append(f"| `{name}` | {kind} | {_notes(prop, name in required)} |")
    return rows


def _type_label(prop: dict, schema: dict) -> str:
    variants = prop.get("anyOf", [prop])
    labels = []
    for v in variants:
        if "$ref" in v:
            target = schema["$defs"][v["$ref"].split("/")[-1]]
            labels.append("one of " + ", ".join(f"`{e}`" for e in target["enum"]))
        elif "enum" in v:
            labels.append("one of " + ", ".join(f"`{e}`" for e in v["enum"]))
        elif v.get("format") == "date-time":
            labels.append("UTC time")
        else:
            labels.append(v.get("type", "any"))
    return " or ".join(labels)


def _notes(prop: dict, required: bool) -> str:
    text = prop.get("description", "")
    if not required:
        text = (text + " Optional.").strip()
    return text.replace("|", "\\|")


def _include(path: Path, language: str) -> str:
    return f"```{language}\n{path.read_text().rstrip()}\n```"


def render(run: Run) -> str:
    s = run.samples
    demo = run.demo
    settings = demo.ctx.settings
    delivery = run.deliveries[-1]
    retry_rows = ["| Attempt | Waits before it |", "|---|---|"]
    for attempt in range(1, settings.webhook_max_attempts):
        d = min(settings.webhook_backoff_cap, settings.webhook_backoff_base * 2 ** (attempt - 1))
        lo = _duration(d / 2)
        hi = _duration(d)
        retry_rows.append(f"| {attempt + 1} | {lo} to {hi} after attempt {attempt} |")

    scope_rows = ["| Scope | Allows |", "|---|---|"] + [
        f"| `{name}` | {text} |" for name, text in SCOPES.items()
    ]
    error_rows = ["| HTTP | `code` | Meaning | What to do |", "|---|---|---|---|"] + [
        f"| {spec.status} | `{code}` | {spec.meaning} | {spec.what_to_do} |"
        for code, spec in sorted(ERRORS.items(), key=lambda kv: (kv[1].status, kv[0]))
    ]
    changelog = []
    for version, items in CHANGELOG:
        changelog.append(f"### {version}")
        changelog.append("")
        changelog += [f"- {item}" for item in items]
        changelog.append("")

    parts = [
        f"# {API_TITLE}: integration guide",
        "",
        f"API version {API_VERSION}. This file is generated by `partner-api-kit handoff` from a",
        "demo instance of the API. Every request and response below was captured from that",
        "instance, and the test suite replays them and fails if any response changes. The",
        "machine-readable spec is `openapi/v1.json`.",
        "",
        "## 1. Versioning",
        "",
        "All paths start with `/v1`. Within v1 we only make additive changes: new endpoints,",
        "new optional request fields, new response fields. Ignore response fields you do not",
        "know. Anything else (removing or renaming a field, changing a type, making a request",
        "field required) ships as `/v2`, and `/v1` keeps running alongside it. New enum values",
        'can appear in responses; treat an unknown `status` as "leave it alone".',
        "",
        "## 2. Authentication",
        "",
        "Each system that calls the API gets its own key, so one can be rotated or revoked",
        "without touching the others. Send it as a bearer token:",
        "",
        "```http",
        "Authorization: Bearer pak_<key id>_<secret>",
        "```",
        "",
        "The key id (`pak_` plus 16 characters) is not secret; quote it when you contact us.",
        "Keep the whole key server-side. We store only a keyed hash of the secret, so we",
        "cannot show it to you again: if you lose it, we issue a new one.",
        "",
        *scope_rows,
        "",
        "**Rotation.** We issue a new key and the old one keeps working for an overlap window",
        "(24 hours by default) so you can deploy the new one without downtime. After the",
        "window, the old key returns `401 invalid_api_key`.",
        "",
        "**Revocation** takes effect on the next request.",
        "",
        "A request without a key:",
        "",
        render_sample(s["no_key"]),
        "",
        "A key without the scope for the endpoint:",
        "",
        render_sample(s["wrong_scope"]),
        "",
        "## 3. Data conventions",
        "",
        "- **Ids** are strings with a type prefix (`wo_`, `site_`, `tech_`, `su_`, `evt_`).",
        "  They never change and are safe to store as foreign keys.",
        "- **Times** are ISO 8601 in UTC, always ending in `Z`, with milliseconds. Times you",
        "  send must include a zone; naive times are rejected.",
        "- **Units** are in field names (`estimated_duration_minutes`).",
        '- **Null** has one documented meaning per field (below). We never send `0` or `""`',
        "  to mean unknown.",
        "",
        "Work order fields:",
        "",
        *_field_rows(WorkOrderV1),
        "",
        "Site fields:",
        "",
        *_field_rows(SiteV1),
        "",
        "## 4. Syncing work orders",
        "",
        "`GET /v1/work_orders` returns work orders oldest change first. Follow `next_cursor`",
        "while `has_more` is true. Then store the last `next_cursor`: passing it on your next",
        "sync returns only work orders that changed since. A work order that changes while you",
        "are paging moves to the end of the order, so you see its new version later in the",
        "same sync. You may see a record more than once; always keep the copy with the newest",
        "`updated_at`. To start from a point in time instead, pass `updated_since` (inclusive)",
        "on the first request.",
        "",
        "First page:",
        "",
        render_sample(s["first_page"]),
        "",
        "Next page, using the cursor:",
        "",
        render_sample(s["next_page"]),
        "",
        "Last page (`has_more` is false). Store this `next_cursor`:",
        "",
        render_sample(s["last_page"]),
        "",
        "Twenty minutes later the cooler job was assigned and scheduled. The next sync, with",
        "the stored cursor, returns only that work order:",
        "",
        render_sample(s["incremental"]),
        "",
        "One work order by id:",
        "",
        render_sample(s["get_work_order"]),
        "",
        "One site by id:",
        "",
        render_sample(s["get_site"]),
        "",
        "A time without a zone is rejected rather than guessed:",
        "",
        render_sample(s["naive_time"]),
        "",
        "## 5. Reporting status changes",
        "",
        "`POST /v1/work_orders/{id}/status_updates` needs the `write:status` scope and an",
        "`Idempotency-Key` header. Generate a new key (a UUID is fine) for each status change",
        "and reuse it when you retry that change after a timeout or a 5xx. A retry with the",
        "same key and body returns the original response with `Idempotent-Replayed: true`",
        "and does not record the change twice. A key is remembered for "
        f"{settings.idempotency_ttl_hours} hours; after that, the same key starts a new request.",
        "",
        render_sample(s["post_status"]),
        "",
        "The same request again, for example after a timeout:",
        "",
        render_sample(s["post_status_retry"]),
        "",
        "The same key with a different body is a bug in the caller and is refused:",
        "",
        render_sample(s["post_status_key_reused"]),
        "",
        "Allowed transitions: `open` to `scheduled`; `scheduled` to `in_progress`;",
        "`in_progress` to `completed`; anything not finished to `cancelled`. Others get 409:",
        "",
        render_sample(s["post_bad_transition"]),
        "",
        "## 6. Webhooks",
        "",
        "We POST a `work_order.updated` event to your HTTPS endpoint whenever a work order",
        "changes, including changes you made. The body is the same work order shape as the",
        "API returns. Answer with any 2xx within 10 seconds; do slow work after responding.",
        "",
        "**Delivery is at least once.** If your endpoint does not answer 2xx we retry with",
        "exponential backoff and jitter; the event keeps its `id`, so dedupe on it. Events",
        "can arrive out of order: compare `data.updated_at` with what you hold.",
        "",
        *retry_rows,
        "",
        f"After {settings.webhook_max_attempts} failed attempts the event is parked, and we "
        "replay it once your endpoint is fixed. After any outage on your side, also sync with "
        "your stored cursor to catch up.",
        "",
        "**Verify every request.** `Webhook-Signature` is `t=<unix seconds>,v1=<hex>`, where",
        "the hex is HMAC-SHA256 of `<t>.` followed by the raw body, keyed with your endpoint",
        "secret (`pakwh_...`). Reject the request if the signature does not match or if `t` is",
        f"more than {DEFAULT_TOLERANCE} seconds from your clock. Compute the HMAC",
        "over the raw bytes, before parsing JSON.",
        "",
        "A captured delivery, signed with the demo secret "
        f"`{demo.webhook_secret}` at {_unix_note(delivery)}:",
        "",
        "<!-- delivery -->",
        "",
        "```http",
        f"POST {delivery['url']}",
        *[f"{k}: {v}" for k, v in delivery["headers"].items()],
        "```",
        "",
        "```json",
        delivery["body"],
        "```",
        "",
        "<!-- /delivery -->",
        "",
        "Python (standard library):",
        "",
        _include(RECEIVERS / "verify_webhook.py", "python"),
        "",
        "Node 18+:",
        "",
        _include(RECEIVERS / "verify_webhook.js", "javascript"),
        "",
        "## 7. Rate limits",
        "",
        "Each key has a per-minute limit (yours is in your onboarding email; the demo",
        "partner key has 120). Responses carry `RateLimit-Limit` and `RateLimit-Remaining`.",
        "Over the limit you get `429 rate_limited` with `Retry-After` in seconds.",
        "",
        "## 8. Errors",
        "",
        "Every error has the same shape, with a stable `code` and a `request_id` to quote:",
        "",
        "```json",
        _json({"error": {"code": "not_found", "message": "...", "request_id": "req_..."}}),
        "```",
        "",
        *error_rows,
        "",
        "## 9. Changelog",
        "",
        *changelog,
    ]
    return "\n".join(parts).rstrip() + "\n"


def _duration(seconds: float) -> str:
    if seconds < 120:
        return f"{seconds:.0f} s"
    if seconds < 7200:
        return f"{seconds / 60:.1f} min"
    return f"{seconds / 3600:.1f} h"


def _unix_note(delivery: dict) -> str:
    t = delivery["headers"]["Webhook-Signature"].split(",")[0].removeprefix("t=")
    return f"unix time {t}"


def generate() -> str:
    return render(run_scenario())


# Parsing, used by the tests -----------------------------------------------------------


def parse_samples(markdown: str) -> dict[str, dict]:
    """Read each sample's request and response back out of a rendered doc."""
    samples = {}
    for chunk in markdown.split("<!-- sample:")[1:]:
        name, _, rest = chunk.partition(" -->")
        rest = rest.split(f"<!-- /sample:{name} -->")[0]
        blocks = _code_blocks(rest)
        request_block = blocks[0][1]
        head, _, body = request_block.partition("\n\n")
        lines = head.splitlines()
        method, url = lines[0].split(" ", 1)
        headers = dict(line.split(": ", 1) for line in lines[1:])
        headers.pop("Content-Type", None)
        status = int(rest.split("Response: `")[1].split(" ")[0])
        response_headers = {}
        for lang, text in blocks[1:]:
            if lang == "http":
                response_headers = dict(line.split(": ", 1) for line in text.splitlines())
        samples[name] = {
            "request": {
                "method": method,
                "url": url,
                "headers": headers,
                "body": json.loads(body) if body.strip() else None,
            },
            "status": status,
            "response_headers": response_headers,
            "response": json.loads(blocks[-1][1]),
        }
    return samples


def parse_delivery(markdown: str) -> dict:
    chunk = markdown.split("<!-- delivery -->")[1].split("<!-- /delivery -->")[0]
    (_, head), (_, body) = _code_blocks(chunk)
    lines = head.splitlines()
    return {
        "url": lines[0].split(" ", 1)[1],
        "headers": dict(line.split(": ", 1) for line in lines[1:]),
        "body": body,
    }


def _code_blocks(text: str) -> list[tuple[str, str]]:
    blocks = []
    parts = text.split("```")
    for i in range(1, len(parts), 2):
        lang, _, content = parts[i].partition("\n")
        blocks.append((lang.strip(), content.rstrip("\n")))
    return blocks
