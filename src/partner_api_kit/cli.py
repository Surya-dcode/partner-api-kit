"""Command line: run the API, manage keys and webhooks, check the spec, write the handoff doc.

Commands that touch the database read PAK_ENV, PAK_DATABASE_URL and PAK_KEY_PEPPER, and
refuse to run in production mode if any is missing, the same way the API does.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import timedelta
from pathlib import Path

from partner_api_kit import compat, db, spec, webhooks
from partner_api_kit.app import build_context
from partner_api_kit.config import Settings


def _context():
    ctx = build_context(Settings.from_env())
    if ctx.problems:
        for problem in ctx.problems:
            print(f"error: {problem}", file=sys.stderr)
        raise SystemExit(2)
    return ctx


def cmd_serve(args) -> int:
    import uvicorn

    from partner_api_kit.app import create_app

    uvicorn.run(create_app(), host=args.host, port=args.port)
    return 0


def cmd_init_db(args) -> int:
    ctx = _context()
    db.create_schema(ctx.engine, ctx.clock.now())
    print("tables created")
    return 0


def cmd_keys(args) -> int:
    ctx = _context()
    if args.action == "create":
        issued = ctx.keys.create(args.consumer, args.scopes.split(","), args.rate_limit)
        print(f"key id: {issued.key_id}")
        print(f"key:    {issued.token}")
        print("Shown once. Send it to the partner over a secure channel.")
    elif args.action == "rotate":
        issued = ctx.keys.rotate(args.key_id, timedelta(hours=args.overlap_hours))
        print(f"new key id: {issued.key_id}")
        print(f"new key:    {issued.token}")
        print(f"{args.key_id} keeps working for {args.overlap_hours:g} hours.")
    elif args.action == "revoke":
        ctx.keys.revoke(args.key_id)
        print(f"{args.key_id} revoked")
    else:
        for row in ctx.keys.list(args.consumer):
            state = "revoked" if row.revoked_at else "active"
            if row.expires_at and not row.revoked_at:
                state = f"expires {row.expires_at.isoformat()}"
            used = row.last_used_at.isoformat() if row.last_used_at else "never"
            print(
                f"{row.key_id}  {row.consumer}  {','.join(row.scopes)}  "
                f"{row.rate_limit_per_minute}/min  {state}  last used {used}"
            )
    return 0


def cmd_webhooks(args) -> int:
    ctx = _context()
    endpoint_id, secret = webhooks.add_endpoint(
        ctx.sessions, ctx.ids, ctx.clock, args.consumer, args.url, args.events.split(",")
    )
    print(f"endpoint: {endpoint_id}")
    print(f"secret:   {secret}")
    return 0


def cmd_outbox(args) -> int:
    ctx = _context()
    if args.action == "dispatch":
        s = ctx.settings
        dispatcher = webhooks.Dispatcher(
            ctx.sessions,
            ctx.clock,
            webhooks.HttpTransport(s.webhook_timeout),
            max_attempts=s.webhook_max_attempts,
            backoff_base=s.webhook_backoff_base,
            backoff_cap=s.webhook_backoff_cap,
        )
        while True:
            stats = dispatcher.run_once()
            print(json.dumps(stats.__dict__))
            if not args.loop:
                return 0
            time.sleep(args.interval)
    if args.action == "dead":
        from sqlalchemy import select

        with ctx.sessions() as session:
            rows = session.scalars(
                select(db.OutboxMessage).where(db.OutboxMessage.status == "dead")
            ).all()
            for row in rows:
                print(f"{row.event_id}  attempts={row.attempts}  last_error={row.last_error}")
        return 0
    count = webhooks.redrive(ctx.sessions, ctx.clock, args.event_id)
    print(f"requeued {count} message(s)")
    return 0


def cmd_openapi(args) -> int:
    path = Path(args.path)
    if args.write:
        spec.write(path)
        print(f"wrote {path}")
        return 0
    if args.check:
        if spec.is_current(path):
            print(f"{path} matches the code")
            return 0
        print(f"{path} is out of date. Run: partner-api-kit openapi --write", file=sys.stderr)
        return 1
    print(spec.render(spec.current_spec()), end="")
    return 0


def cmd_diff(args) -> int:
    changes = compat.diff_files(args.old, args.new)
    print(compat.report(changes))
    return 1 if compat.breaking(changes) else 0


def cmd_handoff(args) -> int:
    from partner_api_kit.handoff import generate

    text = generate()
    path = Path(args.out)
    if args.check:
        if path.exists() and path.read_text() == text:
            print(f"{path} is current")
            return 0
        print(f"{path} is out of date. Run: partner-api-kit handoff", file=sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    print(f"wrote {path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="partner-api-kit")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the API with uvicorn")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("init-db", help="create the tables")
    p.set_defaults(func=cmd_init_db)

    p = sub.add_parser("keys", help="issue, rotate, revoke and list API keys")
    ks = p.add_subparsers(dest="action", required=True)
    k = ks.add_parser("create")
    k.add_argument("--consumer", required=True)
    k.add_argument("--scopes", required=True, help="comma separated")
    k.add_argument("--rate-limit", type=int, default=120, help="requests per minute")
    k = ks.add_parser("rotate")
    k.add_argument("key_id")
    k.add_argument("--overlap-hours", type=float, default=24)
    k = ks.add_parser("revoke")
    k.add_argument("key_id")
    k = ks.add_parser("list")
    k.add_argument("--consumer")
    p.set_defaults(func=cmd_keys)

    p = sub.add_parser("webhooks", help="register a webhook endpoint")
    ws = p.add_subparsers(dest="action", required=True)
    w = ws.add_parser("add")
    w.add_argument("--consumer", required=True)
    w.add_argument("--url", required=True)
    w.add_argument("--events", default="work_order.updated")
    p.set_defaults(func=cmd_webhooks)

    p = sub.add_parser("outbox", help="deliver webhooks and manage dead letters")
    os_ = p.add_subparsers(dest="action", required=True)
    o = os_.add_parser("dispatch")
    o.add_argument("--loop", action="store_true")
    o.add_argument("--interval", type=float, default=1.0)
    os_.add_parser("dead")
    o = os_.add_parser("redrive")
    o.add_argument("event_id")
    p.set_defaults(func=cmd_outbox)

    p = sub.add_parser("openapi", help="print, write or check openapi/v1.json")
    p.add_argument("--path", default=str(spec.SPEC_PATH))
    group = p.add_mutually_exclusive_group()
    group.add_argument("--write", action="store_true")
    group.add_argument("--check", action="store_true")
    p.set_defaults(func=cmd_openapi)

    p = sub.add_parser("diff", help="list changes between two specs; exit 1 if any break clients")
    p.add_argument("old")
    p.add_argument("new")
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser("handoff", help="write the partner handoff doc from a live demo app")
    p.add_argument("--out", default="docs/HANDOFF.md")
    p.add_argument("--check", action="store_true", help="fail if the file is out of date")
    p.set_defaults(func=cmd_handoff)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
