"""Send a VFS status postback to an order's postbackAddress.

Loads an existing order by internal order_id or sourceOrderId (newest
version wins; a base-card id with its `_S<shipment>` suffix is retried
against the stripped main part, mirroring `_find_order_for_vfs_cancel`),
and POSTs a status postback DIRECTLY through
`vfs_service.send_status_postback`. The payload's ``orderId`` is the
SiteFlow ``_id`` the gateway returned to VFS at creation — the gateway's
internal ``order.order_id`` UUID (see `_vfs_order_id`):

  * no Celery worker, no WebhookLog rows, no order status change — the
    real VFS endpoint receives the exact production payload shape;
  * generic body `{"orderId": <order_id>, "status": ...}` for every status;
    `shipped` gets the dedicated body — orderId / shippedDate / status, NO
    logistics (trackingNumber/trackingUrl are always empty and carrier is
    omitted per the VFS contract) — with a clearly-marked SAMPLE shipDate
    (the real one comes from the QPMN package_shipped event, which a
    manual test does not have).

A CUSTOM payload can be supplied as arg 3 — either a path to a JSON file
or inline JSON text. It is sent verbatim (the standard body is skipped)
after two placeholder substitutions on the raw text:

  * ``{orderId}`` -> the order's internal order_id (the SiteFlow ``_id``);
  * ``{status}``  -> the status argument value.

Usage:
    python scripts/test_vfs_webhook.py <order_id|sourceOrderId>                       # status=produced
    python scripts/test_vfs_webhook.py <order_id|sourceOrderId> <status>              # e.g. shipped / printed / cancelled
    python scripts/test_vfs_webhook.py <id> produced payload.json                     # custom body from a file
    python scripts/test_vfs_webhook.py <id> produced '{\"orderId\":\"{orderId}\",\"status\":\"{status}\"}'

Windows quoting warning: PowerShell 5.1 / cmd EAT the double quotes of a
plain '...{"k":"v"}...' inline JSON argument (it reaches Python without
any quotes and fails to parse). Either escape every inner quote as \"
inside the single-quoted string (last example above), or — simplest —
write the payload to a JSON file and pass its path.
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


def _parse_custom_payload(raw: str, order_id_value: str, status_value: str) -> dict:
    """Load the custom payload from inline JSON text or a JSON file path,
    substituting the ``{orderId}`` / ``{status}`` placeholders on the raw
    text before parsing. Returns the dict, or raises SystemExit with a
    readable error."""
    # Shells can leave a symmetric quote wrap on the argument (cmd passes
    # '...' through literally) — strip it before deciding the argument kind.
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    source = "inline JSON"
    if not text.startswith(("{", "[")):
        path = text
        if not os.path.isfile(path):
            print(
                f"Payload argument is neither inline JSON nor an existing file: {raw!r}"
            )
            sys.exit(1)
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
        source = path
    text = text.replace("{orderId}", order_id_value).replace("{status}", status_value)
    try:
        payload = json.loads(text)
    except ValueError as exc:
        print(f"Invalid JSON payload: {exc}")
        if source == "inline JSON":
            print(
                "  hint: Windows shells often EAT the double quotes of inline JSON\n"
                "        (the argument reached Python as: " + text[:200] + ")\n"
                "        - PowerShell 5.1: escape every inner quote as \\\" inside the\n"
                "          single-quoted string:\n"
                "            '{\\\"orderId\\\":\\\"X\\\",\\\"status\\\":\\\"printed\\\"}'\n"
                "        - or put the payload in a JSON file and pass its path\n"
                "          (simplest, no quoting issues)"
            )
        sys.exit(1)
    if not isinstance(payload, dict):
        print(f"Custom payload must be a JSON object, got {type(payload).__name__}.")
        sys.exit(1)
    return payload


def main() -> None:
    if len(sys.argv) < 2:
        print(
            "Usage: python scripts/test_vfs_webhook.py <order_id|sourceOrderId> [status] [payload]\n"
            "  status   defaults to 'produced'; any OrderStatus value works "
            "(produced / printed / shipped / cancelled / ...)\n"
            "  payload  optional custom JSON body — a file path or inline JSON "
            "text, with {orderId}/{status} placeholders"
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
        print(f"  orderId (sent, = _id):      {order.order_id}")
        print(f"  source_order_id (stored):   {order.source_order_id}")
        print(f"  order_data.sourceOrderId:   {(order.order_data or {}).get('sourceOrderId')!r}")
        print(f"  type: {order.type.value}, status: {order.status.value}")
        print(f"  postbackAddress:            {postback_url!r}")
        if not postback_url:
            print("-> No postbackAddress on this order; nothing to send.")
            return

        custom_payload = None
        if len(sys.argv) > 3:
            custom_payload = _parse_custom_payload(
                sys.argv[3], _vfs_order_id(order), event_status.value,
            )
        # The shipped body's shipDate comes from the QPMN package_shipped
        # event; a manual test has none — inject a clearly-marked sample.
        # (The builder keeps only shipDate: tracking fields are always empty
        # and carrier omitted per the no-logistics rule.)
        shipments = None
        if custom_payload is None and event_status == OrderStatus.SHIPPED:
            shipments = [{"shipDate": int(datetime.now(timezone.utc).timestamp() * 1000)}]
            print("-> injected a SAMPLE shipDate for the shipped payload shape")

        # Build the exact body send_status_postback will POST (same builder,
        # same inputs) so the request body is printed on EVERY outcome —
        # including the 5xx/network path, where no result dict comes back.
        # A custom payload is sent verbatim instead of the standard body.
        if custom_payload is not None:
            request_body = custom_payload
            print("-> using CUSTOM payload (standard body skipped)")
        elif event_status == OrderStatus.SHIPPED:
            request_body = vfs_service._build_shipped_payload(order, shipments)
        else:
            request_body = {"orderId": _vfs_order_id(order), "status": event_status.value}
        print(f"\nsending postback: status={event_status.value} -> {postback_url}")
        print("  request headers: {'Content-Type': 'application/json'}")
        print(
            "  request body: "
            + json.dumps(request_body, ensure_ascii=False, indent=2)
        )

        try:
            result = vfs_service.send_status_postback(
                order, event_status.value, shipments=shipments,
                payload_override=custom_payload,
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
