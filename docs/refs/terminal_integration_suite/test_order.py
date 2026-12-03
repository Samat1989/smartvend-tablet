#!/usr/bin/env python3
"""Run a real order against a real terminal, end to end — the machine's side.

Drives `/api/v1/terminal/*` with the machine's own credentials — the same calls
a vending machine makes (see TERMINAL_INTEGRATION.md). There is no separate
testing surface: an order created here is an ordinary order on the terminal's
own rail, and it settles through the same state machine production runs.

The customer's side is not faked: `flow` prints the QR and waits for someone to
scan and pay it, so run it where payments are real (stage).

First activation — no credential yet. Prints the code and claim URL the machine
would show on screen, then waits for an operator to claim it:

    python scripts/test_order.py --env stage enroll \\
        --vm-manufacturer "Acme Vending" --vm-serial SN-4471-A

Full sale (CREATED -> PAID -> CONFIRMED). `--price` is always required; a
`--slot` plus `--product-name` also upserts the terminal's catalog:

    python scripts/test_order.py --env stage -m 1 -t 1 flow --price 50 --slot A1

Env vars: PAYGATE_ENV, BASE_URL, MERCHANT_ID, TERMINAL_ID, TERMINAL_SECRET.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _common import (  # noqa: E402
    ApiError,
    Client,
    add_common_args,
    base_url_for,
    dump,
    heading,
    kv,
    run,
    save_state,
    terminal_client,
    warn,
)

TERMINAL = "/api/v1/terminal"

#: Statuses from which nothing further will happen on its own.
SETTLED = {"confirmed", "refunded", "expired"}
VEND = {"ok": True, "fail": False, "none": None}


# --------------------------------------------------------------------------- #
# Presentation
# --------------------------------------------------------------------------- #
def _print_order(order: dict, *, title: str | None = None) -> None:
    """Print an order. Tolerates a status payload, which carries fewer fields."""
    if title:
        heading(title)
    kv("order", order["id"])
    kv("status", order["status"])
    if order.get("product_name"):
        kv("product", order["product_name"])
    if order.get("amount") is not None:
        kv("amount", f"{order['amount']} {order.get('currency', '')}".strip())
    if order.get("discount_amount"):
        kv("discount", order["discount_amount"])
    kv("expires", order["expires_at"])
    if order.get("vend_status") is not None:
        kv("vend", "ok" if order["vend_status"] else "FAILED")


def _print_qr(order: dict) -> None:
    heading("QR")
    print(f"  {order['qr_payload']}")


# --------------------------------------------------------------------------- #
# Terminal API
# --------------------------------------------------------------------------- #
def _create_order(client: Client, args) -> dict:
    if args.price is None:
        raise ApiError("--price is required to create an order")
    body = {"price": args.price}
    for field in ("slot", "product_name", "currency", "vm_order_id"):
        value = getattr(args, field, None)
        if value is not None:
            body[field] = value
    return client.call("POST", f"{TERMINAL}/orders", body=body)


def _status(client: Client, order_id: int) -> dict:
    return client.call("GET", f"{TERMINAL}/orders/{order_id}/status")


def _poll(client: Client, order_id: int, wanted: set[str], *, timeout: float,
          interval: float = 2.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        current = _status(client, order_id)
        status = current["status"]
        if status != last:
            print(f"  status: {status}")
            last = status
        if status in wanted:
            return current
        if status in SETTLED:
            raise ApiError(f"order settled as {status} while waiting for {'/'.join(wanted)}")
        time.sleep(interval)
    raise ApiError(f"timed out after {timeout:.0f}s waiting for {'/'.join(wanted)} (last={last})")


# --------------------------------------------------------------------------- #
# Subcommands
# --------------------------------------------------------------------------- #
def cmd_enroll(args) -> None:
    """The machine half of first activation: no credential yet."""
    base = base_url_for(args)
    anon = Client(base, None, verbose=args.verbose)
    body = {}
    for field in ("vm_manufacturer", "vm_serial"):
        if getattr(args, field, None) is not None:
            body[field] = getattr(args, field)
    session = anon.call("POST", f"{TERMINAL}/enroll", body=body)

    heading("show this on the machine's screen")
    kv("code", session["code"])
    kv("claim URL", f"{session['claim_url']}   (render as a QR)")
    kv("expires", session["expires_at"])
    print("\n  waiting for an operator to claim it...")

    poller = Client(
        base,
        f"{session['enrollment_id']}:{session['enrollment_secret']}",
        verbose=args.verbose,
    )
    interval = float(session.get("poll_interval_seconds") or 3)
    deadline = time.monotonic() + args.timeout
    path = f"{TERMINAL}/enroll/{session['enrollment_id']}"
    hints = {410: "the enrollment expired before it was claimed"}
    while time.monotonic() < deadline:
        payload = poller.call("GET", path, hints=hints)
        if payload.get("status") == "claimed":
            heading("claimed — the machine's permanent credential")
            kv("TERMINAL_ID", payload["terminal_id"])
            kv("TERMINAL_SECRET", payload["terminal_secret"])
            print("\n  store these in non-volatile memory — they are not reissued.")
            print("  the terminal lands ACTIVE and can take payments immediately.")
            _store_credentials(args, payload)
            return
        time.sleep(interval)
    raise ApiError("timed out waiting to be claimed")


def _store_credentials(args, payload: dict) -> None:
    """Write what an enrollment handed back into the merchant's state file."""
    if args.merchant_id is None:
        return
    terminal_id = payload["terminal_id"]
    path = save_state(
        args.env,
        args.merchant_id,
        {
            "terminals": {
                str(terminal_id): {
                    "id": terminal_id,
                    "secret": payload["terminal_secret"],
                    "bearer": payload.get("bearer")
                    or f"{terminal_id}:{payload['terminal_secret']}",
                }
            }
        },
    )
    kv("stored in", path)


def cmd_order(args) -> None:
    client, _ = terminal_client(args)
    order = _create_order(client, args)
    _print_order(order, title="order")
    _print_qr(order)


def cmd_status(args) -> None:
    client, _ = terminal_client(args)
    payload = _status(client, args.order_id)
    if args.json:
        dump(payload)
        return
    heading(f"order {args.order_id}")
    for key, value in payload.items():
        kv(key, value)


def cmd_confirm(args) -> None:
    client, _ = terminal_client(args)
    order = client.call(
        "POST",
        f"{TERMINAL}/orders/{args.order_id}/confirm",
        body={"vend_status": VEND[args.vend]},
    )
    _print_order(order, title="confirmed")


def cmd_vend(args) -> None:
    client, _ = terminal_client(args)
    order = client.call(
        "POST",
        f"{TERMINAL}/orders/{args.order_id}/vend",
        body={"vend_status": args.status == "ok"},
    )
    _print_order(order, title="vend reported")


def cmd_flow(args) -> None:
    client, _ = terminal_client(args)

    heading("1. creating the order")
    order = _create_order(client, args)
    order_id = order["id"]
    _print_order(order)
    _print_qr(order)

    if order["status"] not in ("created", "paid"):
        raise ApiError(f"active order is in status {order['status']!r}; cannot run flow")

    if order["status"] == "created":
        heading("2. waiting for the payment — scan the QR above")
        _poll(client, order_id, {"paid", "confirmed"}, timeout=args.timeout)
    else:
        print("  already paid — skipping the payment step")

    if args.no_confirm:
        _print_order(_status(client, order_id), title="finished (unconfirmed)")
        warn("an unconfirmed order auto-refunds once the refund timeout fires")
        return

    heading("3. confirming receipt")
    order = client.call(
        "POST",
        f"{TERMINAL}/orders/{order_id}/confirm",
        body={"vend_status": VEND[args.vend]},
    )
    _print_order(order, title="done")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run a real order against a real terminal, end to end.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add_common_args(parser)
    parser.add_argument("-t", "--terminal-id", type=int)
    parser.add_argument("--terminal-secret", help="default: TERMINAL_SECRET, else state file")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_product(sp):
        group = sp.add_argument_group("product")
        group.add_argument("--price", type=int, help="whole tenge (required to create)")
        group.add_argument("--slot", help="catalog slot, e.g. A1 (upserts with --product-name)")
        group.add_argument("--product-name", help="display name; upserts the slot's catalog row")
        group.add_argument("--currency", help="ISO currency (default KZT)")
        group.add_argument("--vm-order-id", help="opaque VM-side order id")

    p = sub.add_parser("enroll", help="first activation: show a claim code and wait")
    p.add_argument("--vm-manufacturer", help="display-only label, e.g. 'Acme Vending'")
    p.add_argument("--vm-serial", help="display-only chassis serial, e.g. 'SN-4471-A'")
    p.add_argument("--timeout", type=float, default=900.0,
                   help="seconds to wait to be claimed (default 900)")
    p.set_defaults(func=cmd_enroll)

    p = sub.add_parser("order", help="create (or reuse) an order and print the QR")
    add_product(p)
    p.set_defaults(func=cmd_order)

    p = sub.add_parser("status", help="print an order's status")
    p.add_argument("order_id", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("confirm", help="report the receipt as shown (PAID -> CONFIRMED)")
    p.add_argument("order_id", type=int)
    p.add_argument("--vend", choices=tuple(VEND), default="none")
    p.set_defaults(func=cmd_confirm)

    p = sub.add_parser("vend", help="report the dispense outcome")
    p.add_argument("order_id", type=int)
    p.add_argument("status", choices=("ok", "fail"))
    p.set_defaults(func=cmd_vend)

    p = sub.add_parser("flow", help="create, wait for the payment, confirm")
    add_product(p)
    p.add_argument("--vend", choices=tuple(VEND), default="none")
    p.add_argument("--no-confirm", action="store_true",
                   help="stop after PAID, to exercise the refund-timeout path")
    p.add_argument("--timeout", type=float, default=180.0,
                   help="seconds to wait for the payment (default 180)")
    p.set_defaults(func=cmd_flow)

    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(run(main))
