"""Send a VFS status postback to an order's postbackAddress.

Loads an existing order by internal order_id or sourceOrderId (newest
version wins; a base-card id with its `_S<shipment>` suffix is retried
against the stripped main part, mirroring `_find_order_for_vfs_cancel`),
resolves the VFS-facing orderId (the RAW `order_data["sourceOrderId"]`
VFS submitted — see `_vfs_order_id`), and POSTs a status postback DIRECTLY
through `vfs_service.send_status_postback`:

  * no Celery worker, no WebhookLog rows, no order status change — the
    real VFS endpoint receives the exact production payload shape;
  * generic body `{"orderId": <raw id>, "status": ...}` for every status;
    `shipped` gets the dedicated body with a clearly-marked SAMPLE shipment
    (tracking fields are read from the QPMN package_shipped event shape,
    which a manual test does not have).

Usage:
    python scripts/test_vfs_webhook.py <order_id|sourceOrderId>              # status=produced
    python scripts/test_vfs_webhook.py <order_id|sourceOrderId> <status>    # e.g. shipped / printed / cancelled
"""
import json
import logging
import os
import re
import sys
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
from app.models.order import Order, OrderStatus
from app.services.vfs import _vfs_order_id, vfs_service

# Base-card shipment suffix — same shape _strip_vfs_shipment_suffix strips
# at intake; parallel-card ids keep their `_S` segment (bearing structure)
# and are NOT retried stripped.
_SUFFIX_RE = re.compile(r"^(.+)_S(\d+)$")


def _find_exact(session: Session, key: str) -> Order | None:
    return session.exec(
        select(Order)
        .where((Order.order_id == key) | (Order.source_order_id == key))
        .order_by(Order.created_at.desc())  # newest version wins on sourceOrderId
    ).first()


def _load_order(session: Session, key: str) -> Order | None:
    """Exact match first (order_id / stored source_order_id); when the key
    carries a base-card shipment suffix, retry with the main part — the
    raw VFS submission lives in order_data["sourceOrderId"], not in the
    stored column."""
    order = _find_exact(session, key)
    if order:
        return order
    match = _SUFFIX_RE.match(key)
    if match:
        return _find_exact(session, match.group(1))
    return None


def main() -> None:
    if len(sys.argv) < 2:
        print(
            "Usage: python scripts/test_vfs_webhook.py <order_id|sourceOrderId> [status]\n"
            "  status defaults to 'produced'; any OrderStatus value works "
            "(produced / printed / shipped / cancelled / ...)."
        )
        return
    key = sys.argv[1]
    status_raw = sys.argv[2] if len(sys.argv) > 2 else "produced"
    try:
        event_status = OrderStatus(status_raw)
    except ValueError:
        valid = ", ".join(s.value for s in OrderStatus)
        print(f"Unknown status '{status_raw}'. Valid: {valid}")
        return

    with Session(engine) as session:
        order = _load_order(session, key)
        if not order:
            print(f"No order found for '{key}' (order_id or sourceOrderId).")
            return

        postback_url = (order.order_data or {}).get("postbackAddress")
        print(f"order: {order.order_id}")
        print(f"  source_order_id (stored):   {order.source_order_id}")
        print(f"  order_data.sourceOrderId:   {(order.order_data or {}).get('sourceOrderId')!r}")
        print(f"  VFS-facing orderId (sent):  {_vfs_order_id(order)}")
        print(f"  type: {order.type.value}, status: {order.status.value}")
        print(f"  postbackAddress:            {postback_url!r}")
        if not postback_url:
            print("-> No postbackAddress on this order; nothing to send.")
            return

        # The shipped body's tracking fields come from the QPMN
        # package_shipped event; a manual test has none — inject a
        # clearly-marked sample so the full shipped shape is exercised.
        shipments = None
        if event_status == OrderStatus.SHIPPED:
            shipments = [{
                "shipDate": int(datetime.now(timezone.utc).timestamp() * 1000),
                "trackingNumber": "TRACK-LOCAL-0001",
                "trackingUrl": "https://track.example/TRACK-LOCAL-0001",
                "company": "SampleCarrier",
            }]
            print("-> injected a SAMPLE shipment for the shipped payload shape")

        # Build the exact body send_status_postback will POST (same builder,
        # same inputs) so the request body is printed on EVERY outcome —
        # including the 5xx/network path, where no result dict comes back.
        request_body = (
            vfs_service._build_shipped_payload(order, shipments)
            if event_status == OrderStatus.SHIPPED
            else {"orderId": _vfs_order_id(order), "status": event_status.value}
        )
        print(f"\nsending postback: status={event_status.value} -> {postback_url}")
        print("  request headers: {'Content-Type': 'application/json'}")
        print(
            "  request body: "
            + json.dumps(request_body, ensure_ascii=False, indent=2)
        )

        try:
            result = vfs_service.send_status_postback(
                order, event_status.value, shipments=shipments,
            )
        except httpx.HTTPStatusError as exc:
            # 5xx — raise_for_status() raised; the response is on the exception.
            resp = exc.response
            print("\nresponse:")
            print(f"  status_code: {resp.status_code}")
            print(f"  response body: {resp.text}")
            print("DIAG_DONE")
            return
        except Exception as exc:
            # Network error before any response arrived — request body above
            # is the full record of what was attempted.
            print(f"\npostback RAISED (network / unexpected): {exc}")
            print("DIAG_DONE")
            return

        print("\nresponse:")
        print(f"  status_code: {result.get('status_code')}")
        response_body = result.get("response")
        if response_body is not None:
            if isinstance(response_body, (dict, list)):
                response_body = json.dumps(response_body, ensure_ascii=False, indent=2)
            print(f"  response body: {response_body}")
        print(f"\nresult: success={result.get('success')}")
        if result.get("message"):
            print(f"  message: {result.get('message')}")

    print("DIAG_DONE")


if __name__ == "__main__":
    main()
