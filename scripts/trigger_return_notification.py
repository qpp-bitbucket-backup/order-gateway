"""Locally trigger the return/rework order notification email pipeline.

Simulates a return transition (or any status change) on an existing order
WITHOUT touching the order's status: creates the NotificationEmailLog rows
via enqueue_status_change_email (level row + return_rework category row
when the rule matches) and then runs notify_order_status_email
SYNCHRONOUSLY — no Celery worker needed. Real emails go out through
whatever transport is configured (SendGrid / SMTP); recipients come from
the client's notification_config.

Usage:
    python scripts/trigger_return_notification.py                          # newest SHIPPED order, returning
    python scripts/trigger_return_notification.py <order_id|sourceOrderId> # specified order, returning
    python scripts/trigger_return_notification.py <order> <to_status>      # e.g. returncompleted / produced / failed
    python scripts/trigger_return_notification.py <order> parallel_card_cancel        # [RETURN] parallel-card cancel email (return_rework group)
    python scripts/trigger_return_notification.py <order> parallel_card_cancel return # same, wording = base card return request

Notes:
  * arg 2 = target status of the simulated transition (default "returning").
    On a rework order ANY status exercises the [REWORK] tag; on regular
    orders returning / returncompleted exercise the [RETURN] tag and the
    detailed return template (returncompleted switches the intro/subject
    to "Return Completed").
  * "parallel_card_cancel" is a special mode (not a status): the order must
    be a PARALLEL_CARD; it creates ONLY the return_rework category row —
    exactly like the real cancel_parallel_cards_of_base flow (no level row,
    no VFS/OMS postback). Arg 3 picks the wording: "cancel" (default) =
    "base card X was cancelled.", "return" = "base card X received a return
    request.". The subject prefix is [RETURN] (a parallel card's cancel is
    after-sales mail).
  * Repeatable: each run appends new NotificationEmailLog rows; the order
    status is never modified. Simulating "returning" or "returncompleted"
    may additionally append a clearly-marked sample order_return_requested
    log entry (the detailed return email reads the return payload from it)
    when the order has no real one; simulating "shipped" on a REWORK order
    inserts a clearly-marked sample order_shipments row (the [REWORK]
    shipped email's Shipments section reads it) when none exist.
  * Related: push_notify.py re-dispatches EXISTING log rows (by id); this
    script CREATES new rows from a simulated transition.
"""
import os
import sys

# Add project root to Python path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import datetime, timezone
import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

from sqlmodel import Session, select

from app.core.database import engine
from app.models.client import Client
from app.models.notification import (
    NotificationEmailLog,
    return_rework_notification_category,
    status_notification_level,
)
from app.models.order import Order, OrderStatus, OrderType
from app.models.shipment import OrderShipment
from app.services.order import order_service, parse_parallel_card_id
from app.services.order_notifications import (
    enqueue_return_rework_category_email,
    enqueue_status_change_email,
)
from app.tasks.notifications import notify_order_status_email


def _load_order(session: Session, key: str) -> Order:
    query = select(Order).where(
        (Order.order_id == key) | (Order.source_order_id == key)
    ).order_by(Order.created_at.desc())  # newest version wins on sourceOrderId
    order = session.exec(query).first()
    if order:
        return order
    return session.exec(
        select(Order).order_by(Order.created_at.desc())  # fall back: newest
    ).first()


def _load_default_order(session: Session) -> Order:
    shipped = session.exec(
        select(Order)
        .where(Order.status == OrderStatus.SHIPPED)
        .order_by(Order.created_at.desc())
    ).first()
    return shipped or session.exec(
        select(Order).order_by(Order.created_at.desc())
    ).first()


def _print_client_config(session: Session, order: Order) -> None:
    if not order.store_id:
        print(f"store: {order.store_id!r} (no client lookup possible)")
        return
    client = session.exec(
        select(Client).where(Client.store_id == order.store_id)
    ).first()
    if not client:
        print(f"store: {order.store_id} — NO client row; all emails will be skipped")
        return
    config = client.notification_config or {}
    print(f"store: {order.store_id} ({client.name})")
    for key in ("info", "warning", "error", "return_rework"):
        setting = config.get(key) or {}
        print(
            f"  notification_config.{key}: enabled={setting.get('enabled', False)}, "
            f"emails={setting.get('emails') or []}"
        )
    if not (config.get("return_rework") or {}).get("enabled"):
        print(
            "  -> return_rework NOT enabled: the category row will be marked "
            "skipped (level row still fires per its own config)"
        )


def _simulate_parallel_card_cancel(session: Session, order: Order, trigger: str) -> None:
    """Create the return_rework category row for a parallel-card cancel —
    exactly the row the real cancel_parallel_cards_of_base flow creates
    (category row ONLY: no level row, no VFS/OMS postback) — and run the
    email task synchronously. The order's status is never modified."""
    if trigger not in ("cancel", "return"):
        trigger = "cancel"
    parsed = parse_parallel_card_id(order.source_order_id)
    base_id = parsed[0] if parsed else order.source_order_id
    cause = (
        f"base card {base_id} was cancelled."
        if trigger == "cancel"
        else f"base card {base_id} received a return request."
    )
    message = f"Parallel card cancelled: {cause}"
    level = status_notification_level(OrderStatus.CANCELLED)

    print(
        f"\nsimulated parallel card cancel (trigger={trigger}, "
        f"level={level.value}): {message}"
    )

    dispatched: list = []
    notify_order_status_email.delay = lambda **kw: dispatched.append(kw["log_id"])
    log_id = enqueue_return_rework_category_email(
        session, order, order.status, OrderStatus.CANCELLED, level, message,
    )
    if log_id is None:
        print("No category row created (transition is email-muted).")
        return

    print(f"created NotificationEmailLog row {log_id}; running task synchronously...")
    for lid in dispatched:
        notify_order_status_email(log_id=lid)

    print("\nresults:")
    for row in session.exec(
        select(NotificationEmailLog)
        .where(NotificationEmailLog.id.in_(dispatched))
        .order_by(NotificationEmailLog.id)
    ).all():
        print(
            f"  log {row.id} [return_rework] to_status={row.to_status} "
            f"level={row.level} -> {row.process_status.value}"
        )
        print(f"    recipients: {row.recipients}")
        if row.details:
            print(f"    details: {row.details}")


def main() -> None:
    key = sys.argv[1] if len(sys.argv) > 1 else None
    to_status_raw = sys.argv[2] if len(sys.argv) > 2 else "returning"
    try:
        to_status = OrderStatus(to_status_raw)
    except ValueError:
        if to_status_raw != "parallel_card_cancel":
            valid = ", ".join(s.value for s in OrderStatus)
            print(
                f"Unknown status '{to_status_raw}'. Valid: {valid} "
                "(or the special mode 'parallel_card_cancel')"
            )
            return
        to_status = None  # special mode, parsed below
    with Session(engine) as session:
        order = _load_order(session, key) if key else _load_default_order(session)
        if not order:
            print("No orders in the database — nothing to trigger.")
            return

        print(f"order: {order.order_id}")
        print(f"  sourceOrderId: {order.source_order_id}")
        print(f"  type: {order.type.value}, status: {order.status.value}")
        _print_client_config(session, order)

        if to_status is None:
            if order.type != OrderType.PARALLEL_CARD:
                print(
                    f"\nparallel_card_cancel only applies to parallel cards; "
                    f"order {order.order_id} is type '{order.type.value}'."
                )
                return
            _simulate_parallel_card_cancel(
                session, order, sys.argv[3] if len(sys.argv) > 3 else "cancel",
            )
            print("DIAG_DONE")
            return

        level = status_notification_level(to_status)
        category = return_rework_notification_category(order, to_status)
        message = (
            f"[local-trigger] simulated {to_status.value} transition "
            f"(order status NOT changed; was/still {order.status.value})"
        )
        print(
            f"\nsimulated transition: {order.status.value} -> {to_status.value} "
            f"(level={level.value}, return_rework={'yes' if category else 'no'})"
        )

        # The detailed return email (returning AND returncompleted — they
        # share the same template) reads the return_request payload from the
        # order's order_return_requested log entry — real flows get it from
        # OrderService.return_order. For a simulated transition on an order
        # with no recorded request, inject a clearly-marked sample so the
        # email renders in full locally.
        if to_status in (OrderStatus.RETURNING, OrderStatus.RETURN_COMPLETED) and not any(
            e.get("action") == "order_return_requested" and e.get("return_request")
            for e in (order.logs or [])
        ):
            first_item = ((order.order_data or {}).get("items") or [{}])[0]
            # OMS vocabulary: the metadata sku (description or sku) with a
            # trailing -QTY<n> suffix — what _qpmn_return_items strips/matches.
            match_key = str(first_item.get("description") or first_item.get("sku") or "SAMPLE-SKU")
            sample_request = {
                "reason": "Customer reported damaged items (local-trigger sample)",
                "isFullReturn": False,
                "items": [{"sku": f"{match_key}-QTY1", "quantity": 1}],
                "trackingNumber": "TRACK-LOCAL-0001",
                "carrierName": "SampleCarrier",
                "trackingUrl": "",
            }
            order_service.append_log(
                order, "order_return_requested",
                "[local-trigger] sample return request payload for email rendering",
                extra={"return_request": sample_request},
            )
            session.add(order)
            session.commit()
            print("-> injected a sample order_return_requested log entry (order has no real return request)")

        # The rework shipped email ([REWORK] row) includes a Shipments
        # section read from the order_shipments table — real flows persist
        # it in the package_shipped webhook handler. For a simulated
        # transition on an order with no shipment rows, insert a
        # clearly-marked sample so the section renders in full locally.
        if (
            order.type == OrderType.REWORK
            and to_status == OrderStatus.SHIPPED
            and not session.exec(
                select(OrderShipment).where(OrderShipment.order_id == order.order_id)
            ).first()
        ):
            first_item = ((order.order_data or {}).get("items") or [{}])[0]
            session.add(OrderShipment(
                order_id=order.order_id,
                store_order_id=order.store_order_id,
                qpmn_shipment_id="SAMPLE-LOCAL",
                tracking_number="TRACK-LOCAL-0001",
                tracking_url="",
                carrier="SampleCarrier",
                ship_date=datetime.now(timezone.utc),
                items=[{"itemId": str(first_item.get("sku") or "SAMPLE-ITEM"), "quantity": 1}],
            ))
            session.commit()
            print("-> injected a sample order_shipments row (order has no real shipment)")

        # Capture the dispatches instead of enqueueing to the broker, then
        # run the task synchronously so no Celery worker is required.
        dispatched: list = []
        notify_order_status_email.delay = lambda **kw: dispatched.append(kw["log_id"])

        log_id = enqueue_status_change_email(
            session, order, order.status, to_status, level, message,
        )
        if log_id is None:
            print("No log rows created (transition is email-muted: pending/processing).")
            return

        print(f"created {len(dispatched)} NotificationEmailLog row(s); running task synchronously...")
        for lid in dispatched:
            notify_order_status_email(log_id=lid)

        print("\nresults:")
        for row in session.exec(
            select(NotificationEmailLog)
            .where(NotificationEmailLog.id.in_(dispatched))
            .order_by(NotificationEmailLog.id)
        ).all():
            label = "return_rework" if row.category else "level"
            print(
                f"  log {row.id} [{label}] to_status={row.to_status} "
                f"level={row.level} -> {row.process_status.value}"
            )
            print(f"    recipients: {row.recipients}")
            if row.details:
                print(f"    details: {row.details}")

    print("DIAG_DONE")


if __name__ == "__main__":
    main()
