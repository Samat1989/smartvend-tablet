import { createClient } from "https://esm.sh/@supabase/supabase-js@2.118.0";
import { DeviceChannel } from "../_shared/device_channel.ts";
import { runPaymentWindow } from "../_shared/rt_payment.ts";

// static_qr payment: the phone sends only machid + items (id + count). The
// secret stays server-side; the amount is recomputed from inventory. Initiates
// a SmartVend/Kaspi payment_request, records a pending order, returns the Kaspi
// link, and then KEEPS POLLING payment_result server-side in the background
// (EdgeRuntime.waitUntil) — SmartVend auto-refunds if payment_result isn't
// polled within ~1 min, and the customer's browser is asleep while they pay in
// the Kaspi app, so the server must keep the confirmation window open itself.
const PAYMENT_URL = "https://levending.smartvend.kz/payment_request";
const RESULT_URL = "https://levending.smartvend.kz/payment_result";
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
};

// Клиенту уходит только стабильный код (витрина переводит его сама). Тексты
// шлюза, имена товаров и детали БД остаются в логах функции.
class PayError extends Error {
  constructor(public code: string, detail?: string) { super(detail ?? code); }
}

async function sign(appkey, randstr, timestamp) {
  const combined = [appkey, randstr, timestamp].sort().join("");
  const buf = await crypto.subtle.digest("SHA-1", new TextEncoder().encode(combined));
  return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, "0")).join("");
}

// Poll payment_result once; if paid (code 1) claim the pending order and record
// the sale + stock exactly once. Returns true when the order is settled (paid
// and recorded, or already completed by another poller) so the caller can stop.
async function finalizeIfPaid(supabase, orderid, machid, appkey) {
  const { data: po } = await supabase
    .from("pending_orders").select("*").eq("orderid", orderid).single();
  if (!po) return true;                 // gone — stop
  if (po.status === "completed") return true;

  const timestamp = new Date().toISOString().replace(/[-:T]/g, "").split(".")[0];
  const randstr = Math.random().toString(36).substring(2, 18).padEnd(16, "0");
  const s = await sign(appkey, randstr, timestamp);
  const form = new URLSearchParams();
  form.append("ver", "v1");
  form.append("orderid", orderid);
  form.append("torderid", po.torderid ?? "");
  form.append("machid", String(machid));
  form.append("channelid", "36");
  form.append("randstr", randstr);
  form.append("timestamp", timestamp);
  form.append("sign", s);

  let res;
  try {
    const r = await fetch(RESULT_URL, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: form.toString(),
    });
    res = await r.json();
  } catch (_) {
    return false; // transient — keep polling
  }
  if (parseInt(res.code) !== 1) return false;

  // Claim + sale + items + stock, all inside one Postgres transaction. This
  // used to be five separate round-trips starting with the claim, so any
  // failure after it left the order no longer `pending` — money captured,
  // nothing recorded, and no retry path. Now a failure commits nothing and
  // the order stays claimable by the next poll.
  const { data: fin, error: finErr } = await supabase
    .rpc("finalize_paid_order", { p_orderid: orderid });
  if (finErr) {
    // Deliberately NOT swallowed: returning false keeps the polling loop
    // alive so the next tick retries a still-pending order.
    console.error("finalize_paid_order failed", orderid, finErr.message);
    return false;
  }
  // 'already' — another invocation got there first. 'unknown' — no such
  // order. Both mean "stop polling", same as success.
  console.log("finalize_paid_order", orderid, fin?.status ?? "?");
  return true;
}

// Keep the payment_result window open right after the QR is shown: poll every
// 10s for ~90s (covers scan -> Kaspi app -> pay), independent of the browser.
async function backgroundPoll(supabase, orderid, machid, appkey) {
  const deadline = Date.now() + 60_000; // poll for ~1 minute
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 12_000)); // every 12s
    try {
      if (await finalizeIfPaid(supabase, orderid, machid, appkey)) return;
    } catch (_) { /* keep going */ }
  }
}

Deno.serve(async (req) => {
  if (req.method === "OPTIONS") return new Response("ok", { headers: cors });
  let rtChannel = null;
  try {
    const { token, marketId, items } = await req.json();
    if (!Array.isArray(items) || items.length === 0) {
      throw new PayError("bad_request");
    }

    const supabase = createClient(
      Deno.env.get("SUPABASE_URL") ?? "",
      Deno.env.get("SUPABASE_SERVICE_ROLE_KEY") ?? "",
    );

    // Resolve the machine by its unguessable qr_token (preferred — keeps the
    // machid out of the browser) or by legacy marketId. The secret stays here.
    let market, mErr;
    if (token) {
      ({ data: market, error: mErr } = await supabase
        .from("micromarkets").select("id, secret, open_seconds").eq("qr_token", token).single());
    } else {
      ({ data: market, error: mErr } = await supabase
        .from("micromarkets").select("id, secret, open_seconds").eq("id", parseInt(marketId)).single());
    }
    if (mErr || !market) throw new PayError("market_not_found");
    const numericId = market.id;
    const appkey = (market.secret || "").trim();

    const ids = items.map((i) => i.id).filter(Boolean);
    const { data: invRows, error: invErr } = await supabase
      .from("inventory").select("id, name, price, stock").in("id", ids).eq("micromarket_id", numericId);
    if (invErr) throw new PayError("internal", "inventory lookup failed");
    const byId = new Map((invRows ?? []).map((r) => [r.id, r]));

    let totalTenge = 0;
    const cart = [];
    const names = [];
    for (const it of items) {
      const row = byId.get(it.id);
      if (!row) throw new PayError("item_unavailable");
      const qty = Math.max(1, parseInt(it.count) || 1);
      if ((row.stock ?? 0) < qty) throw new PayError("out_of_stock", `out of stock: ${row.name}`);
      totalTenge += Number(row.price) * qty;
      cart.push({ id: row.id, price: Number(row.price), count: qty });
      names.push(row.name);
    }
    if (totalTenge <= 0) throw new PayError("bad_request", "empty order");
    const totalCents = Math.round(totalTenge * 100);
    const orderName = names.join(", ").substring(0, 50) || "Micromart";

    // Realtime path (board on firmware/esp-rt, row in device_rt). The board has
    // to answer a ping BEFORE the QR exists: once SmartVend issues it, the
    // only safe way out for an unreachable board is the auto-refund. Machines
    // without a device_rt row skip all of this and stay on MQTT + complete-order.
    const { data: rt } = await supabase
      .from("device_rt").select("topic, key, device_id").eq("machid", numericId).maybeSingle();
    if (rt) {
      supabase.rpc("sweep_door_pending").then(() => {}, () => {});
      try {
        rtChannel = await DeviceChannel.open(supabase, rt.topic, rt.device_id ?? "");
        const pong = await rtChannel.ping(3000);
        if (!pong) throw new Error("no pong");
      } catch (e) {
        console.log(`[rt ${numericId}] offline before QR:`, (e as Error).message);
        await rtChannel?.close();
        return new Response(JSON.stringify({ error: "offline" }), {
          status: 409, headers: { ...cors, "Content-Type": "application/json" },
        });
      }
    }

    const timestamp = new Date().toISOString().replace(/[-:T]/g, "").split(".")[0].substring(0, 14);
    const randstr = Math.random().toString(36).substring(2, 18).padEnd(16, "0");
    const s = await sign(appkey, randstr, timestamp);
    const orderid = `${numericId}${timestamp}${randstr.substring(0, 6)}`.substring(0, 59);

    const form = new URLSearchParams();
    form.append("ver", "v1");
    form.append("orderid", orderid);
    form.append("machid", String(numericId));
    form.append("trackno", "01");
    form.append("name", orderName);
    form.append("price", String(totalCents));
    form.append("channelid", "36");
    form.append("randstr", randstr);
    form.append("timestamp", timestamp);
    form.append("sign", s);

    const controller = new AbortController();
    const tid = setTimeout(() => controller.abort(), 12000);
    let result;
    try {
      const resp = await fetch(PAYMENT_URL, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: form.toString(),
        signal: controller.signal,
      });
      clearTimeout(tid);
      const text = await resp.text();
      try { result = JSON.parse(text); }
      catch { throw new PayError("gateway_error", `bad gateway response: ${text.substring(0, 60)}`); }
    } catch (e) {
      clearTimeout(tid);
      if (e.name === "AbortError") throw new PayError("gateway_timeout");
      throw e;
    }

    if (Number(result.code) !== 1) {
      throw new PayError("gateway_error", `SmartVend: ${result.msg || "error"} (code ${result.code})`);
    }
    const qrAt = Date.now();

    await supabase.from("pending_orders").upsert({
      orderid: result.orderid,
      torderid: result.torderid,
      micromarket_id: numericId,
      amount: totalTenge,
      cart,
      status: "pending",
    }, { onConflict: "orderid" });

    // Realtime path: this invocation keeps the board's channel open for the
    // whole payment window — poll while the board is in Presence, record the
    // sale on code=1, send a signed `open`, record what the door did.
    if (rtChannel) {
      const payWindow = runPaymentWindow(supabase, rtChannel, {
        orderid: result.orderid,
        torderid: result.torderid,
        machid: numericId,
        seconds: market.open_seconds ?? 20,
        appkey,
        key: rt!.key,
        qrAt,
      });
      try {
        // deno-lint-ignore no-explicit-any
        (globalThis as any).EdgeRuntime?.waitUntil(payWindow);
      } catch (_) { /* waitUntil unavailable — the promise still runs */ }
      rtChannel = null; // owned by the payment window now
    }

    const response = new Response(
      JSON.stringify({ paymentUrl: result.twocode, orderid: result.orderid, torderid: result.torderid }),
      { headers: { ...cors, "Content-Type": "application/json" } },
    );

    // TEMPORARILY DISABLED to test the ESP32-relay finalization path in
    // isolation (the relay POSTs {orderid} to complete-order on MQTT payment).
    // Re-enable to restore the server-side confirmation backstop for web-only
    // markets without a relay.
    // try {
    //   globalThis.EdgeRuntime?.waitUntil(
    //     backgroundPoll(supabase, result.orderid, numericId, appkey),
    //   );
    // } catch (_) { /* waitUntil unavailable */ }

    return response;
  } catch (error) {
    await rtChannel?.close();
    const code = error instanceof PayError ? error.code : "internal";
    console.error("create-payment failed:", code, error.message);
    const status = code === "internal" || code.startsWith("gateway_") ? 502 : 400;
    return new Response(JSON.stringify({ error: code }), {
      status, headers: { ...cors, "Content-Type": "application/json" },
    });
  }
});
