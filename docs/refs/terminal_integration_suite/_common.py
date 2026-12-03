"""Shared plumbing for the operator CLIs.

The task scripts (merchant_register, terminal_claim, test_order) all speak to
the same deployments with the same three bearer shapes and persist to the same
state file. That is one format and one set of failure messages, so it lives in
one module rather than being copied into each and drifting.

Stdlib only (urllib) — no pip install, runs on a bare stage host too. Copy this
file alongside whichever script you are carrying: they import it rather than
duplicating it, so it is not optional.

--- The state file ---------------------------------------------------------
Creating a merchant writes `.paygate/{env}_merchant_{id}.json`, holding
the merchant bearer, the terminals and their catalogs. Afterwards every script
is pointed at work with `-m <merchant_id>` (and `-t <terminal_id>`), and reads
its credentials from there.

The env prefix is load-bearing: merchant 7 on stage and merchant 7 on prod are
different merchants, and a flat `merchant_7.json` would let one silently stand
in for the other.

The file holds live secrets, so the directory is 0700 and files are 0600.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

#: Deployment -> base URL. `--base-url` overrides the address without changing
#: which state file is used, so pointing `--env stage` at a tunnel still reads
#: and writes stage_merchant_*.json.
ENVS = {
    "local": "http://localhost:8000",
    "dev": "https://paygatedev.smartvend.kz",
    "stage": "https://paygatestage.smartvend.kz",
    "prod": "https://paygate.smartvend.kz",
}

DEFAULT_ENV = "stage"

#: Keys whose values are credentials. Redacted by `state` unless asked for.
SECRET_KEYS = frozenset({"bearer", "secret", "api_key"})

_TIMEOUT = 30


class ApiError(RuntimeError):
    """An HTTP call failed, or the deployment refused it. Already human-readable."""


class StateError(RuntimeError):
    """The state file is missing, unreadable, or does not hold what was asked for."""


# --------------------------------------------------------------------------- #
# HTTP (stdlib urllib)
# --------------------------------------------------------------------------- #
def request(method: str, url: str, *, headers=None, json_body=None):
    """Return (status, body). A 4xx is data, not an exception — callers decide."""
    data = None
    headers = dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()
    except urllib.error.URLError as exc:
        raise ApiError(f"cannot reach {url}: {exc.reason}") from exc


def _detail(payload: Any) -> str:
    if isinstance(payload, dict):
        detail = payload.get("detail", payload)
        if isinstance(detail, list):  # pydantic 422
            return "; ".join(
                f"{'.'.join(str(p) for p in d.get('loc', [])[1:])}: {d.get('msg')}"
                for d in detail
                if isinstance(d, dict)
            )
        return str(detail)
    return str(payload)


def json_or_raise(status: int, body: str, ctx: str, *, hints: dict | None = None):
    """Parse a response, or raise with the clearest explanation available.

    `hints` maps a status code to a message that explains the *deployment*
    rather than the request — a rail that is switched off reads as a bare 409
    otherwise, which sends you looking for a typo in the request.
    """
    try:
        payload = json.loads(body) if body else {}
    except json.JSONDecodeError:
        payload = {"raw": body}
    if status >= 400:
        if hints and status in hints:
            raise ApiError(f"{ctx} -> HTTP {status}: {hints[status]}")
        raise ApiError(f"{ctx} -> HTTP {status}: {_detail(payload)}")
    return payload


class Client:
    """One deployment, one bearer."""

    def __init__(self, base_url: str, bearer: str | None, *, verbose: bool = False):
        self.base = base_url.rstrip("/")
        self.bearer = bearer
        self.verbose = verbose

    def _headers(self):
        return {"Authorization": f"Bearer {self.bearer}"} if self.bearer else {}

    def log(self, msg: str) -> None:
        if self.verbose:
            print(f"  · {msg}", file=sys.stderr)

    def call(self, method: str, path: str, *, body=None, params=None, hints=None):
        url = f"{self.base}{path}"
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url = f"{url}?{urllib.parse.urlencode(clean)}"
        self.log(f"{method} {url}" + (f" {json.dumps(body)}" if body is not None else ""))
        status, raw = request(method, url, headers=self._headers(), json_body=body)
        self.log(f"-> {status} {raw[:400]}")
        if status == 204:
            return None
        return json_or_raise(status, raw, f"{method} {path}", hints=hints)


# --------------------------------------------------------------------------- #
# State file
# --------------------------------------------------------------------------- #
def state_dir() -> Path:
    return Path(os.environ.get("PAYGATE_STATE_DIR") or ".paygate")


def state_path(env: str, merchant_id: int) -> Path:
    return state_dir() / f"{env}_merchant_{merchant_id}.json"


def load_state(env: str, merchant_id: int) -> dict:
    path = state_path(env, merchant_id)
    if not path.exists():
        raise StateError(
            f"no state for merchant {merchant_id} in {env} ({path}).\n"
            f"       create it first, or pass credentials explicitly "
            f"(--bearer / MERCHANT_BEARER)."
        )
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(f"cannot read {path}: {exc}") from exc


def save_state(env: str, merchant_id: int, updates: dict) -> Path:
    """Deep-merge `updates` into the merchant's state file and return its path.

    Merging, not replacing: rewriting one key must not drop the merchant
    credential, and claiming a second terminal must not drop the first. Written via a temp file
    and os.replace so an interrupted run cannot leave a truncated credential
    store behind.
    """
    directory = state_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state_path(env, merchant_id)

    current: dict = {}
    if path.exists():
        try:
            current = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            # A corrupt file must not block the write that would fix it.
            current = {}

    merged = _deep_merge(current, updates)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, indent=2, sort_keys=True, default=str) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def _deep_merge(base: dict, updates: dict) -> dict:
    out = dict(base)
    for key, value in updates.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def redact(value: Any, *, show_secrets: bool = False) -> Any:
    if show_secrets:
        return value
    if isinstance(value, dict):
        return {k: ("***" if k in SECRET_KEYS and v else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def terminal_from_state(state: dict, terminal_id: int) -> dict:
    entry = (state.get("terminals") or {}).get(str(terminal_id))
    if entry is None:
        known = ", ".join(sorted(state.get("terminals") or {})) or "none"
        raise StateError(f"terminal {terminal_id} is not in this merchant's state (known: {known})")
    return entry


# --------------------------------------------------------------------------- #
# Argument plumbing
# --------------------------------------------------------------------------- #
def add_common_args(parser: argparse.ArgumentParser, *, merchant: bool = True) -> None:
    parser.add_argument(
        "--env",
        choices=sorted(ENVS),
        default=os.environ.get("PAYGATE_ENV", DEFAULT_ENV),
        help=f"target deployment; also selects the state file (default: {DEFAULT_ENV})",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("BASE_URL"),
        help="override the address for --env without changing the state file",
    )
    if merchant:
        parser.add_argument(
            "-m",
            "--merchant-id",
            type=int,
            default=_int_env("MERCHANT_ID"),
            help="merchant id; credentials are read from its state file",
        )
    parser.add_argument("-v", "--verbose", action="store_true", help="print raw HTTP")


def _int_env(name: str) -> int | None:
    raw = os.environ.get(name)
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def base_url_for(args) -> str:
    return args.base_url or ENVS[args.env]


def admin_client(args) -> Client:
    """Build a client holding the admin API key.

    The admin key is a raw bearer, not `<id>:<secret>` — the admin surface
    accepts exactly one credential shape and a merchant bearer is not it.
    """
    key = getattr(args, "admin_key", None) or os.environ.get("ADMIN_API_KEY")
    if not key:
        raise StateError(
            "no admin key: set ADMIN_API_KEY or pass --admin-key.\n"
            "       it is one of the server's ADMIN_API_KEYS, sent as a raw "
            "bearer (not id:secret)."
        )
    return Client(base_url_for(args), key, verbose=args.verbose)


def merchant_client(args, *, hints: dict | None = None) -> tuple[Client, dict]:
    """Build a merchant-bearer client, and return the state alongside it.

    Precedence is explicit flag -> environment variable -> state file, so the
    scripts still work for someone who pastes a bearer by hand and never
    registers anything.
    """
    bearer = getattr(args, "bearer", None) or os.environ.get("MERCHANT_BEARER")
    state: dict = {}
    if bearer is None:
        if args.merchant_id is None:
            raise StateError("no merchant selected: pass -m <merchant_id>, or set MERCHANT_BEARER")
        state = load_state(args.env, args.merchant_id)
        bearer = (state.get("credential") or {}).get("bearer")
        if not bearer:
            raise StateError(
                f"state for merchant {args.merchant_id} holds no merchant bearer.\n"
                f"       a state file written before the key moved onto the merchant\n"
                f"       row holds a dead `api_client` block — reissue with:\n"
                f"       merchant_register.py -m {args.merchant_id} create-key"
            )
    elif args.merchant_id is not None:
        try:
            state = load_state(args.env, args.merchant_id)
        except StateError:
            state = {}
    return Client(base_url_for(args), bearer, verbose=args.verbose), state


def terminal_client(args) -> tuple[Client, dict]:
    """Build a terminal-bearer client, and return the state alongside it.

    The terminal bearer is `<terminal_id>:<secret>` — the same *shape* as the
    merchant's key over a different id space, and the credential a real machine
    holds. Worth knowing when a call 401s: a pasted merchant bearer parses fine
    here and simply resolves to the wrong terminal, or to none. Precedence
    matches `merchant_client`: explicit flag -> environment -> state file, so
    this still works for someone holding only what a machine was issued.

    A claimed terminal's secret went to the machine, not to the operator, so the
    state file may legitimately hold no secret for it. Say that rather than
    reporting a bare lookup failure.
    """
    secret = getattr(args, "terminal_secret", None) or os.environ.get("TERMINAL_SECRET")
    terminal_id = args.terminal_id or _int_env("TERMINAL_ID")
    state: dict = {}

    if secret is None:
        if terminal_id is None:
            raise StateError(
                "no terminal selected: pass -t <terminal_id> (with -m), or set "
                "TERMINAL_ID and TERMINAL_SECRET"
            )
        if args.merchant_id is None:
            raise StateError(
                f"terminal {terminal_id} needs a secret: pass -m <merchant_id> to read "
                f"it from the state file, or set TERMINAL_SECRET"
            )
        state = load_state(args.env, args.merchant_id)
        entry = terminal_from_state(state, int(terminal_id))
        secret = entry.get("secret")
        if not secret:
            raise StateError(
                f"terminal {terminal_id} has no stored secret — it was claimed, so the "
                f"credential went to the machine itself. Pass --terminal-secret, or "
                f"rotate it: terminal_claim.py -m {args.merchant_id} rotate -t {terminal_id}"
            )

    if terminal_id is None:
        raise StateError("a terminal secret was given without -t <terminal_id>")
    bearer = f"{terminal_id}:{secret}"
    return Client(base_url_for(args), bearer, verbose=args.verbose), state


ADMIN_HINTS = {
    401: (
        "not authenticated — check ADMIN_API_KEY. Note an empty ADMIN_API_KEYS "
        "on the server disables the admin API entirely rather than allowing all"
    ),
}


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def heading(text: str) -> None:
    print(f"\n{text}")


def kv(label: str, value: Any, *, indent: int = 2) -> None:
    print(f"{' ' * indent}{label + ':':<24}{value}")


def warn(text: str) -> None:
    print(f"  ! {text}")


def dump(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def catalog_items(specs: list[str] | None) -> list[dict]:
    """Parse repeated `--item SLOT:NAME:PRICE` into CatalogItemIn bodies.

    rsplit on the last two colons so a product name may contain one.
    """
    items = []
    for spec in specs or []:
        parts = spec.rsplit(":", 2)
        if len(parts) != 3:
            raise ApiError(f"--item must be SLOT:NAME:PRICE, got {spec!r}")
        slot, name, price = parts
        try:
            amount = int(price)
        except ValueError:
            raise ApiError(f"--item price must be whole tenge, got {price!r}") from None
        items.append({"slot": slot, "product_name": name, "price": amount, "currency": "KZT"})
    return items


def run(main_fn, argv=None) -> int:
    """Shared entry point: turn our two error types into a clean exit code."""
    try:
        return main_fn(argv) or 0
    except (ApiError, StateError) as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
