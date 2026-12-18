"""Trigger QPMN webhooks against the order gateway — single events or the
full production sequence.

Loads an existing order (by internal order_id, sourceOrderId — with the
base-card suffix-stripped retry — or the QPMN store_order_id), resolves the
store's HMAC key, then pushes signed events to the gateway's webhook
endpoint (the same production path QPMN itself hits):

* ``all`` (the default) pushes the PRODUCTION SEQUENCE in one run, covering
  EVERY captured line item: ``order_item_audited`` × each item →
  ``order_item_produced`` × each item → ``package_shipped``. Every event
  goes through the real handler, so the gateway PERSISTS the effects to
  the DB: status transitions (PRINTREADY → PRINTED, aggregate PRODUCED
  once ALL items are produced → SHIPPED), inbound/outbound WebhookLog rows,
  and the OrderShipment record for the shipped step (sample tracking
  data). Notify tasks (OMS/VFS) are dispatched as usual — the Celery
  broker must be running.
* Any single event type works too (order_item_received / order_item_audited
  / order_item_produced / order_item_failed / order_item_canceled /
  package_shipped / order_return_completed). Item events target the FIRST
  captured line item by default; pass a specific line item as the 3rd
  argument — either its QPMN line item id OR its 1-based sequence number
  (1, 2, 3 …) in the captured order.

The order's CURRENT status is printed first — the gateway validates state
transitions, so pick an order in a suitable starting state (the ``all``
sequence expects PROCESSING/RECEIVED-ish). Multi-item orders: only the
first captured item id is used, so the aggregate PRODUCED step may not
complete (shipped still lands).

Usage:
    python scripts/trigger_qpmn_webhook.py <order_id|sourceOrderId|store_order_id> [event|all] [item|gateway_url] [gateway_url]
        event        default "all" (per-item audited→produced + shipped)
        item         line item id OR 1-based sequence number (1, 2, 3 …);
                     single item events only, default = first captured item
        gateway_url  default http://localhost:8000; recognized automatically
                     when it starts with http(s)://, so both argument orders
                     (item then URL, or URL then item) work
"""
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timezone

# Add project root to Python path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

import httpx
from sqlmodel import Session, select

from app.core.database import engine
from app.models.client import Client
from app.models.order import Order

ITEM_EVENTS = {
    "order_item_received",
    "order_item_audited",
    "order_item_produced",
    "order_item_failed",
    "order_item_canceled",
}
VALID_EVENTS = ITEM_EVENTS | {"package_shipped", "order_return_completed"}
PRODUCTION_SEQUENCE = ["order_item_audited", "order_item_produced", "package_shipped"]
DEFAULT_GATEWAY = "http://localhost:8000"

# Base-card shipment suffix — same shape _strip_vfs_shipment_suffix strips
# at intake; parallel-card ids keep their `_S` segment (bearing structure)
# and are NOT retried stripped.
_SUFFIX_RE = re.compile(r"^(.+)_S(\d+)$")


def _find_exact(session: Session, key: str) -> Order | None:
    return session.exec(
        select(Order)
        .where(
            (Order.order_id == key)
            | (Order.source_order_id == key)
            | (Order.store_order_id == key)
        )
        .order_by(Order.created_at.desc())  # newest version wins
    ).first()


def _load_order(session: Session, key: str) -> Order | None:
    order = _find_exact(session, key)
    if order:
        return order
    match = _SUFFIX_RE.match(key)
    if match:
        return _find_exact(session, match.group(1))
    return None


def _sample_tracking(order_pk: int) -> str:
    """Sample tracking number convention: SF + YYYYMMDD + the order
    table's integer primary key — short, unique, traceable to the row."""
    return f"SF{datetime.now(timezone.utc).strftime('%Y%m%d')}{order_pk}"


def _build_payload(event_type: str, qpmn_order_id: int, item_id: str, order_pk: int) -> dict:
    """Build the event body per the QPMN webhook spec (§5.4.x). Shipment
    data is a clearly-marked sample (SF+date+order-PK tracking)."""
    if event_type in ITEM_EVENTS:
        return {"id": item_id, "orderId": qpmn_order_id, "status": event_type}

    if event_type == "package_shipped":
        tracking = _sample_tracking(order_pk)
        return {
            "id": 999,
            "orderId": qpmn_order_id,
            "trackingNumber": tracking,
            "trackingUrl": f"https://track.example/{tracking}",
            "company": "SampleCarrier",
            "shipDate": int(datetime.now(timezone.utc).timestamp() * 1000),
            "items": [{"itemId": item_id, "quantity": 1}],
        }

    # order_return_completed — QpmnReturnCompletedEvent (§5.4.3/§6.7).
    tracking = _sample_tracking(order_pk)
    return {
        "orderId": qpmn_order_id,
        "returnOrder": {
            "id": 123,
            "returnType": "REJECTION",
            "reason": "local-trigger sample return",
            "items": [{"id": item_id, "qty": 1}],
            "returnShipments": [{
                "trackingNumber": tracking,
                "carrierCode": "SF",
                "carrierName": "SampleCarrier",
            }],
        },
    }


def _push(webhook_url: str, store_key: str, event_type: str, payload: dict, label: str) -> dict:
    """Sign and POST one event; returns {"ok": bool, "status_code", "body"}."""
    body = json.dumps(payload).encode("utf-8")
    signature = hmac.new(store_key.encode("utf-8"), body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "x-qpmn-event-type": event_type,
        "x-qpmn-event-id": str(uuid.uuid4()),  # fresh per push — no dedup
        "x-qpmn-hmac-sha256": signature,
    }
    print(f"\n=== {label} ===")
    print("  request body: " + json.dumps(payload, ensure_ascii=False))
    try:
        resp = httpx.post(webhook_url, content=body, headers=headers, timeout=30.0)
    except Exception as exc:
        print(f"  push RAISED (gateway unreachable?): {exc}")
        return {"ok": False, "error": str(exc)}
    print(f"  response: HTTP {resp.status_code} {resp.text}")
    ok = resp.status_code == 200
    try:
        ok = ok and bool(resp.json().get("success"))
    except ValueError:
        pass
    return {"ok": ok, "status_code": resp.status_code}


def main() -> None:
    if len(sys.argv) < 2:
        print(
            "Usage: python scripts/trigger_qpmn_webhook.py "
            "<order_id|sourceOrderId|store_order_id> [event|all] [item|gateway_url] [gateway_url]\n"
            f"  event        default 'all' = per-item "
            f"{'>'.join(PRODUCTION_SEQUENCE[:-1])} for EVERY captured item, "
            "then shipped once\n"
            f"               or one single event: {', '.join(sorted(VALID_EVENTS))}\n"
            "  item         line item id OR 1-based sequence number (1, 2, 3 …) "
            "— single item events, default = first captured item\n"
            f"  gateway_url  default {DEFAULT_GATEWAY}; auto-detected when it "
            "starts with http(s):// (both argument orders work)"
        )
        return
    key = sys.argv[1]
    event_arg = sys.argv[2] if len(sys.argv) > 2 else "all"
    if event_arg != "all" and event_arg not in VALID_EVENTS:
        print(
            f"Unknown event '{event_arg}'. Valid: all (per-item production "
            f"sequence) or {', '.join(sorted(VALID_EVENTS))}"
        )
        return

    # Arg 3 doubles as the item selector OR the gateway URL (http…), so an
    # item can be passed without spelling out the default gateway; arg 4
    # takes the other role.
    raw_arg3 = sys.argv[3] if len(sys.argv) > 3 else None
    raw_arg4 = sys.argv[4] if len(sys.argv) > 4 else None
    if raw_arg3 and raw_arg3.lower().startswith(("http://", "https://")):
        gateway = raw_arg3
        item_arg = raw_arg4
    else:
        item_arg = raw_arg3
        gateway = raw_arg4 or DEFAULT_GATEWAY
    webhook_url = f"{gateway.rstrip('/')}/api/webhook/qpmn/order-status"

    with Session(engine) as session:
        order = _load_order(session, key)
        if not order:
            print(f"No order found for '{key}' (order_id / sourceOrderId / store_order_id).")
            return
        if not order.store_order_id:
            print(
                f"Order {order.order_id} has no store_order_id (never pushed to QPMN) — "
                "QPMN events cannot reference it."
            )
            return
        try:
            qpmn_order_id = int(order.store_order_id)
        except ValueError:
            print(
                f"Order {order.order_id} store_order_id '{order.store_order_id}' is not "
                "numeric — QPMN webhook payloads carry a numeric orderId."
            )
            return

        client = (
            session.exec(select(Client).where(Client.store_id == order.store_id)).first()
            if order.store_id else None
        )
        if not client or not client.store_key:
            print(
                f"No active client row with a store_key for store '{order.store_id}' — "
                "cannot sign the webhook."
            )
            return

        print(f"order: {order.order_id}")
        print(f"  source_order_id (stored): {order.source_order_id}")
        print(f"  type: {order.type.value}, current status: {order.status.value}")
        print(f"  QPMN orderId (payload):   {qpmn_order_id}")
        print(f"  item ids:                 {order.store_order_item_ids or '(none captured — SAMPLE id used)'}")
        print(f"  store: {order.store_id} ({client.name})")
        print(f"  gateway: {webhook_url}")

        # Item targeting: 'all' covers EVERY captured line item; a single
        # item event targets the first (or the arg-3 selector: exact line
        # item id, or a 1-based sequence number into the captured list).
        item_ids = list(order.store_order_item_ids or [])
        if item_arg:
            if item_ids and item_arg in item_ids:
                item_ids = [item_arg]
            elif (
                item_arg.isdigit() and item_ids
                and 1 <= int(item_arg) <= len(item_ids)
            ):
                resolved = item_ids[int(item_arg) - 1]
                print(f"-> item arg '{item_arg}' is a 1-based sequence → line item {resolved}")
                item_ids = [resolved]
            else:
                print(
                    f"-> item arg '{item_arg}' matches no captured line item id "
                    f"{item_ids} and is not a sequence in 1..{len(item_ids)}; "
                    "pushing anyway (QPMN keys items by id)."
                )
                item_ids = [item_arg]
        elif not item_ids:
            item_ids = ["item-sample-1"]

        if event_arg == "all":
            # Per-item audited → per-item produced → shipped: every item
            # gets its events, so the aggregate PRODUCED transition (needs
            # ALL items produced) completes for multi-item orders.
            plan = (
                [("order_item_audited", iid) for iid in item_ids]
                + [("order_item_produced", iid) for iid in item_ids]
                + [("package_shipped", item_ids[0])]
            )
        else:
            if event_arg in ITEM_EVENTS and len(item_ids) > 1 and not item_arg:
                print(
                    f"-> order has {len(item_ids)} items; single-event mode "
                    f"targets the FIRST ({item_ids[0]}). Pass a line item id or "
                    "its 1-based sequence (1, 2, 3 …) as the 3rd argument to "
                    "target a specific item."
                )
            plan = [(event_arg, item_ids[0])]

        print(f"\ntriggering {len(plan)} webhook push(es)")
        results = []
        for event_type, item_id in plan:
            label = event_type if len(item_ids) <= 1 and not item_arg else f"{event_type} [item {item_id}]"
            payload = _build_payload(event_type, qpmn_order_id, item_id, order.id)
            results.append((label, _push(webhook_url, client.store_key, event_type, payload, label)))

        print("\nsummary:")
        for event_type, result in results:
            print(f"  {event_type}: {'OK' if result.get('ok') else 'FAILED'}")
        failed = [e for e, r in results if not r.get("ok")]
        if failed:
            print(f"-> {len(failed)} event(s) failed — check the responses above "
                  "(state-transition order, broker availability).")
        else:
            print("-> all events delivered. The gateway persisted the status "
                  "transitions / webhook logs / shipment record to the DB.")

    print("DIAG_DONE")


if __name__ == "__main__":
    main()
