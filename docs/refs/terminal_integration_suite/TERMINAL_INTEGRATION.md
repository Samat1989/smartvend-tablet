# Terminal integration guide

For firmware engineers adding SmartVend as a payment method to a vending
machine. This is the whole protocol: two phases, six endpoints.

You do not register anything with us ahead of time. There are no factory
credentials, no batch files, no per-machine setup on our side. A machine you
build gets its credential from us the first time an operator turns it on and
asks for one.

- **Integration environment:** `https://paygatestage.smartvend.kz` — real Kaspi
  payments, scoped so they never mix with production. Build against this.
- **Production:** issued to you separately. The base URL is the only thing that
  changes.
- **Reference client:** [`scripts/test_order.py`](scripts/test_order.py) —
  stdlib-only Python that makes the machine's side of enrollment and of a QR
  sale (cash sales are not in it). Run it against stage and pay the QR it prints
  with a real Kaspi app to see the expected traffic, or as a conformance check
  against your own implementation.

All requests and responses are JSON. All amounts are **whole tenge** — integers,
no decimals, no minor unit.

---

## Phase 1 — Enrollment (once, on first activation)

The machine has no credential. The operator selects SmartVend in your payment
menu; you obtain a code, show it, and wait.

### 1. Open an enrollment

```http
POST /api/v1/terminal/enroll
Content-Type: application/json

{ "vm_manufacturer": "Acme Vending", "vm_serial": "SN-4471-A" }
```

Both fields are optional. Send them if you have them: the operator sees them
while claiming and uses them to confirm they are claiming the machine in front
of them rather than a neighbouring one. We treat them as **display text only** —
they are never used to identify or authenticate the machine, are not required to
be unique, and nothing breaks if two machines report the same serial. The `vm_`
prefix is there to say so: these are the vending machine's own labels, not an
identity we issue.

```json
{
  "enrollment_id": "kJ3s...",
  "enrollment_secret": "9fJ...",
  "code": "PTZ7-VV6R",
  "claim_url": "https://paygatestage.smartvend.kz/terminals/claim?code=PTZ7-VV6R",
  "expires_at": "2026-07-30T13:12:54Z",
  "poll_interval_seconds": 3
}
```

**Display both** `code` and a QR encoding `claim_url`. The QR is the fast path —
the operator scans it and lands on the claim form with the code already filled
in. The printed code is the fallback when scanning is inconvenient.

Rate-limited per source IP. If you get **429**, honour `Retry-After`.

### 2. Poll until claimed

```http
GET /api/v1/terminal/enroll/{enrollment_id}
Authorization: Bearer {enrollment_id}:{enrollment_secret}
```

Poll every `poll_interval_seconds`.

| Status | Meaning | What to do |
|---|---|---|
| **202** | Not claimed yet | Keep polling, keep the code on screen |
| **200** | Claimed | Store the credential, leave enrollment mode |
| **410** | Expired | Stop. Start a new enrollment and show the new code |
| **401** | Bad credential | Stop. This is a bug in your header |
| **429** | Polling too fast | Back off per `Retry-After` |

The 200 body:

```json
{
  "status": "claimed",
  "terminal_id": 2,
  "terminal_secret": "HmmCTDzp...",
  "bearer": "2:HmmCTDzp..."
}
```

**Write `terminal_id` and `terminal_secret` to non-volatile storage before you
acknowledge anything else.** They are the machine's permanent identity. We keep
them retrievable for a few minutes after the claim — so a dropped response is
recoverable by simply polling again — but after that the machine needs the
operator's help to get a working credential (see *Re-enrollment* below).

The terminal is `active` on arrival and can take payments immediately.

### Re-enrollment

Enrollment is a first-life event. A machine that changes owners keeps its
credential — the transfer happens on our side and needs nothing from firmware.

Do **not** re-enroll on every boot, and do not discard a stored credential on a
routine factory reset unless the operator explicitly asks to unbind the machine.
Because we have no hardware identity, a machine that enrolls again is by default
a *new terminal* to us: it gets a new `terminal_id`, and the operator's order history
stays with the old one.

A machine that genuinely lost its credential can be recovered, but only because
the operator vouches for it. **Nothing changes on your side**: enrol exactly as
in Phase 1 and display the code. Instead of claiming it as a new machine, the
operator opens the existing terminal in their panel and enters that code, which
asserts "this code and that terminal are the same hardware". You then collect a
credential from the same poll endpoint, carrying the **original** `terminal_id`.

So a code you display may come back as either a new `terminal_id` or the old one.
Treat whatever the poll returns as authoritative and overwrite what you stored —
do not assume the id is new.

---

## Phase 2 — Payments (every sale)

All calls: `Authorization: Bearer {terminal_id}:{terminal_secret}`.

### 3. Create an order and get the QR

```http
POST /api/v1/terminal/orders
{ "price": 150, "slot": "A1", "product_name": "Cola" }
```

- `price` is **required** and authoritative — it is what the customer pays.
- `slot` + `product_name` also upsert that slot in the machine's catalog, so the
  operator's panel stays in sync with what is physically loaded. Send `slot`
  alone to reuse the name the operator already configured; send neither for a
  one-off sale.
- `vm_order_id` (optional) is an opaque string of yours, stored for correlation.

```json
{
  "id": 1,
  "terminal_id": 2,
  "status": "created",
  "product_name": "Cola",
  "amount": 150,
  "discount_amount": 30,
  "currency": "KZT",
  "qr_payload": "https://kaspi.kz/pay/Smartvend?service_id=4680&7363=order-1",
  "vend_status": null,
  "receipt_confirmed_at": null,
  "expires_at": "2026-07-30T13:01:34Z",
  "created_at": "2026-07-30T12:59:34Z"
}
```

Render `qr_payload` as a QR for the customer. It is an opaque string — do not
parse it; its shape differs per payment rail and may change.

> **`amount` is always what to credit.**
>
> `amount` is the full price — always dispense against it, exactly as before.
> `discount_amount` is informational only: how much of that the operator is
> running as a discount (happy hours, say). `0` on an ordinary sale. The
> customer may be charged less than `amount`, but the machine's credit is
> unaffected — you never need to do arithmetic on these two fields.

`id` is the order's identity — use it for every follow-up call.

**201** for a new order, **200** when you are getting an order back rather than a
new one. Both are success.

A machine holds one open order at a time, and `vm_order_id` decides what happens
when you ask for another while one is open — so **send it, reuse it when you
retry, and change it for each new sale**:

- **Same `vm_order_id`** → you get the same order and the same `qr_payload`
  back, with a **200**. Nothing new is minted. Retry as often as you need after a
  timeout or a lost response.
- **A different `vm_order_id`** → the open order is closed and a fresh one is
  minted (**201**), even if it had not expired yet. You never have to cancel
  first, and you are never stuck behind an order the customer walked away from.

Omit `vm_order_id` and we compare the request instead — same `price` and `slot`
counts as a retry, a different `price` starts a new order. That is a reasonable
guess, not a guarantee.

Two consequences worth designing for:

- **Stop showing the old QR** once you get a **201** back. The previous one is no
  longer yours, and its `order_id` will not go `paid`.
- **A payment against a closed order is refunded automatically.** We cannot
  revoke a QR that Kaspi already minted, so a customer who pays one late is
  charged and then refunded. That order never reaches `paid`, and the machine
  must not vend for it.

### 4. Poll the order

```http
GET /api/v1/terminal/orders/{order_id}/status
```

`created` → `paid` → `confirmed`, or `expired` if nobody pays before
`expires_at`. Poll until `paid`, then stop showing the QR.

The status response carries `amount` and `discount_amount` too, and it is the
only place you will learn about a **gift**: an operator can waive an order
that is still `created`, which flips it straight to `paid` with `amount`
unchanged and `discount_amount` equal to the full price. Nobody paid
anything, and the machine should vend exactly as it would for a real payment.
Credit `amount`, as always, and confirm as usual.

Every authenticated call, this one included, updates the machine's *last seen*
time in the operator's fleet view. Polling is most of your traffic, so that
time stays current while the machine is busy. An idle machine that makes no
calls goes stale.

### 5. Confirm receipt — **time-critical**

```http
POST /api/v1/terminal/orders/{order_id}/confirm
{ "vend_status": true }
```

Call this **as soon as you see `paid`**. If we do not hear from you within the
refund window, we automatically refund the customer on the assumption the
machine never got the money. That window is short (one minute in production).

`vend_status` is optional here and reports whether the product actually came
out. Send it if you already know; otherwise confirm first and report separately.

### 6. Report the vend outcome

```http
POST /api/v1/terminal/orders/{order_id}/vend
{ "vend_status": false }
```

Dispensing is a separate axis from payment: the customer can pay and the machine
can still fail to vend. Report honestly. If the operator has enabled
auto-refund-on-dispense-failure, `false` triggers the customer's refund — that
policy is theirs to set, and your job is only to tell the truth about what
happened.

### Cash sales

Some machines take cash directly, with no QR, no bank and no customer's phone
involved. For those, skip steps 3–5 entirely and call this instead:

```http
POST /api/v1/terminal/orders/cash
{ "price": 100 }
```

- `price` is required — the amount collected, in whole tenge.
- `slot` + `product_name` are optional and work exactly as on order creation
  (step 3): send them if your hardware knows what fired — an MDB terminal
  typically does — and they upsert the machine's catalog the same way. Omit
  both if the amount doesn't correspond to any priced item at all (e.g. a
  water dispenser that fills however much cash went in); the order is then
  labeled generically instead of being tied to a slot.
- `vm_order_id` (optional) works the same as on order creation — send it, and
  a retry with the same value returns the same order (**200**) instead of
  recording the sale a second time (**201**).

```json
{
  "id": 7,
  "terminal_id": 2,
  "status": "confirmed",
  "product_name": "Cash sale",
  "amount": 100,
  "discount_amount": 0,
  "currency": "KZT",
  "qr_payload": "",
  "vend_status": null,
  "receipt_confirmed_at": "2026-07-30T12:59:34Z",
  "expires_at": "2026-07-30T12:59:34Z",
  "created_at": "2026-07-30T12:59:34Z"
}
```

The order comes back already `confirmed` — there is no `paid` state, nothing
to poll, and nothing to call `confirm` on. The money and the product have
already changed hands by the time you call this, so there is no refund
window either. **A cash order can never be refunded** through us, by the
operator or automatically, because there is no gateway transaction behind it
to reverse.

Step 6 (`POST /orders/{order_id}/vend`) still works afterwards if you want to
report a dispense failure — but even on a machine with auto-refund-on-
dispense-failure enabled, a cash order is never refunded by it, for the same
reason.

---

## Errors

A `403 terminal payments are disabled` applies to **starting a sale only**. An order the
machine already holds keeps working: it can still be paid, confirmed, reported on and
refunded, and retrying the *same* order request still returns it. Do not discard an open
order or its QR because a later request was refused.

| Status | Meaning | Firmware behaviour |
|---|---|---|
| **401** | Bad or missing credential | Stop. Do not retry — the credential is wrong |
| **403** | Terminal suspended or revoked (`terminal is suspended` / `terminal is revoked`), payments switched off for this machine (`terminal payments are disabled`), or the machine was switched to static-QR sales (`terminal is headless; it takes payment from its static QR`) | Stop and display a service message. Read `detail` to tell them apart: the first is the operator's own doing and they can undo it from their panel; the second is a commercial hold only we can lift; the third means the machine sells from a sticker on its chassis and must not show its own QR |
| **404** | Unknown order, or a slot with no configured product | Fix the request; do not retry as-is |
| **409** | Conflicting state (e.g. confirming an expired order). May carry `existing_order_id` | Read the body; do not blind-retry |
| **410** | Enrollment lifetime ended | Start a new enrollment |
| **422** | Malformed request | Bug in your request. Do not retry |
| **429** | Rate limited | Back off for `Retry-After` seconds |
| **503** | Upstream payment provider unavailable. Carries `Retry-After` | Safe to retry as-is — nothing was created |

**503 on order creation is fully rolled back.** No order exists, and the machine
is not left holding an open one. Retry after the given delay.

---

## Checklist

- [ ] Credential written to non-volatile storage before anything else
- [ ] Enrollment code **and** QR both shown on screen
- [ ] Enrollment retried with a fresh code on 410
- [ ] `confirm` called immediately on `paid` — the refund window is short
- [ ] `qr_payload` rendered verbatim, never parsed
- [ ] `Retry-After` honoured on 429 and 503
- [ ] 401 and 403 stop the loop instead of retrying
- [ ] Vend failures reported truthfully
- [ ] Cash sales (if the machine takes cash) call `/orders/cash`, not `/orders` — and never expect a refund on one
- [ ] Verified end to end against stage with real Kaspi payments
