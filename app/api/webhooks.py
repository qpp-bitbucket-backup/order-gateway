"""QPMN order status webhook endpoints."""
import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import ValidationError
from sqlalchemy.orm.attributes import flag_modified
from sqlmodel import Session, select

from app.core.database import get_session
from app.core.sentry_alerts import ALERTS, capture_integration_alert
from app.models.client import Client
from app.models.order import Order, OrderStatus, OrderType, can_transition, is_item_event_superseded, EVENT_STATUS_MAP, OMS_STATUS_MAP
from app.models.shipment import OrderShipment
from app.models.webhook_log import WebhookLog, WebhookDirection, WebhookProcessStatus
from app.schemas.webhook import QpmnOrderItemEvent, QpmnPackageShippedEvent, QpmnReturnCompletedEvent, WebhookResponse
from app.services.order import NON_CANCELLABLE_STATUSES, order_service
from app.services.order_notifications import enqueue_status_change_email, record_status_change
from app.tasks.notifications import notify_oms, notify_vfs

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/webhook/qpmn",
    tags=["Webhooks"],
)

_WEBHOOK_INBOUND_ALERTS = ALERTS["webhook_inbound"]

# For a single-item order, the "printed" and "produced" pushes are both
# triggered by the same order_item_produced event — this delays the
# "produced" OMS push so it never lands before (or indistinguishably close
# to) "printed", without relying on queue ordering.
PRODUCED_NOTIFY_DELAY_SECONDS = 3


def _capture_qpmn_alert(alert_key: str, order_id: Optional[str] = None, **format_args) -> None:
    """Capture an inbound QPMN webhook processing failure to Sentry.

    These are "soft" failures — the endpoint still returns HTTP 200 with
    ``success: false`` (per QPMN's expected ack shape), so nothing here ever
    raises and Sentry's FastAPI integration would never see them on its own.
    """
    capture_integration_alert(
        _WEBHOOK_INBOUND_ALERTS[alert_key], order_id=order_id,
        format_args={"order_id": order_id, **format_args}, component="qpmn_webhook_inbound",
    )


def _verify_qpmn_signature(session: Session, raw_body: bytes, signature: Optional[str]) -> Optional[Client]:
    """Verify ``x-qpmn-hmac-sha256`` against ``hex(HMAC-SHA256(key=store_token, message=raw_body))``.

    Per the QPMN webhook push spec (§5.5), the store token used as the HMAC
    key is the same one issued for calling QPMN's own open API — stored
    per-client in ``Client.store_key``. The push body carries no store
    identifier (only the optional, unverified ``x-qpmn-store-domain``
    header), so the matching client is found by trying every active
    client's key — fine at our current client count, revisit if it grows
    large enough to matter. Returns the matched ``Client`` on success,
    ``None`` on failure.
    """
    if not signature:
        return None
    clients = session.exec(select(Client).where(Client.is_active == True)).all()
    for client in clients:
        if not client.store_key:
            continue
        expected = hmac.new(client.store_key.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, signature.lower()):
            return client
    return None


def _notify_component_printed(
    session: Session, order: Order, item_id_value: Optional[str], x_qpmn_event_id: Optional[str],
) -> None:
    """TI-65: notify OMS/VFS of a single component's completion ("printed"),
    independent of whether this event also advances the order's own status —
    QPMN sends one order_item_produced event per item, and OMS wants to know
    about each one, not just the first (which is the only one the pre-TI-65
    flow ever notified, since every later item's event was silently SKIPPED
    as superseded).
    """
    oms_status = OMS_STATUS_MAP[OrderStatus.PRINTED]
    oms_log = WebhookLog(
        direction=WebhookDirection.OUTBOUND, source="OMS",
        order_id=order.order_id, source_order_id=order.source_order_id,
        store_order_id=order.store_order_id, store_order_item_id=item_id_value,
        event_id=x_qpmn_event_id, event_status="order_item_produced",
        payload={"orderNo": order.order_id, "status": oms_status, "shipments": []},
        process_status=WebhookProcessStatus.RECEIVED,
    )
    session.add(oms_log)
    session.commit()
    session.refresh(oms_log)
    notify_oms.delay(webhook_log_id=oms_log.id, order_id=order.order_id, event_status=oms_status, shipments=None)

    vfs_log = WebhookLog(
        direction=WebhookDirection.OUTBOUND, source="VFS",
        order_id=order.order_id, source_order_id=order.source_order_id,
        store_order_id=order.store_order_id, store_order_item_id=item_id_value,
        event_id=x_qpmn_event_id, event_status="order_item_produced",
        payload={"sourceOrderId": order.source_order_id, "status": OrderStatus.PRINTED.value, "shipments": []},
        process_status=WebhookProcessStatus.RECEIVED,
    )
    session.add(vfs_log)
    session.commit()
    session.refresh(vfs_log)
    notify_vfs.delay(webhook_log_id=vfs_log.id, order_id=order.order_id, event_status=OrderStatus.PRINTED.value, shipments=None)


def _record_produced_item_and_maybe_complete(
    session: Session, order: Order, item_id_value: Optional[str], x_qpmn_event_id: Optional[str],
) -> None:
    """TI-65: record ``item_id_value`` as produced and, once every item QPMN
    was pushed for this order (``order.store_order_item_ids``, captured from
    the create-order response — see ``_extract_store_order_item_ids`` in
    app/tasks/orders.py) has reported produced, advance the order to
    ``PRODUCED`` and notify OMS (only — not VFS) of that aggregate status.

    A no-op (order stays wherever it is) if ``store_order_item_ids`` was
    never captured (e.g. an order pushed before this feature existed) —
    there is no way to know the expected item count, so we simply never
    reach "all produced" for it.
    """
    if item_id_value:
        if order.produced_item_ids is None:
            order.produced_item_ids = []
        if item_id_value not in order.produced_item_ids:
            order.produced_item_ids = [*order.produced_item_ids, item_id_value]
            flag_modified(order, "produced_item_ids")
            session.add(order)
            session.commit()

    expected = set(order.store_order_item_ids or [])
    produced = set(order.produced_item_ids or [])
    if not expected or not expected.issubset(produced):
        return
    if not can_transition(order.status, OrderStatus.PRODUCED):
        # Already PRODUCED (or moved further, e.g. SHIPPED/CANCELLED) — nothing to do.
        return

    produced_msg = "All order items produced — status updated to 'produced'"
    from_status, level = record_status_change(
        order, OrderStatus.PRODUCED, "qpmn_status_webhook", produced_msg,
        worker="webhook_handler", extra={"event_status": "order_item_produced"},
    )
    session.add(order)
    session.commit()
    enqueue_status_change_email(session, order, from_status, OrderStatus.PRODUCED, level, produced_msg)

    produced_oms_status = OMS_STATUS_MAP[OrderStatus.PRODUCED]
    oms_log = WebhookLog(
        direction=WebhookDirection.OUTBOUND, source="OMS",
        order_id=order.order_id, source_order_id=order.source_order_id,
        store_order_id=order.store_order_id,
        event_id=x_qpmn_event_id, event_status="order_produced",
        payload={"orderNo": order.order_id, "status": produced_oms_status, "shipments": []},
        process_status=WebhookProcessStatus.RECEIVED,
    )
    session.add(oms_log)
    session.commit()
    session.refresh(oms_log)
    # Delayed (see PRODUCED_NOTIFY_DELAY_SECONDS) so it never lands before
    # the "printed" push this same event also triggers. OMS only — VFS is
    # not notified of the aggregate "produced" status.
    notify_oms.apply_async(
        kwargs={"webhook_log_id": oms_log.id, "order_id": order.order_id,
                "event_status": produced_oms_status, "shipments": None},
        countdown=PRODUCED_NOTIFY_DELAY_SECONDS,
    )


_CANCEL_EVENT_STATUSES = ("order_cancelled", "order_item_canceled")


def _cancel_channel_needs_delivery(session: Session, order: Order, source: str) -> bool:
    """Decide whether the order_item_canceled echo should (re-)deliver the
    cancel notification to *source*:

    - delivered (PROCESSED) or in-flight (RECEIVED, incl. retries) -> no
    - deliberately skipped by the cancel-path flags (SKIPPED marker) -> no
    - FAILED (attempted, retries exhausted) or no log at all -> yes

    The SKIPPED markers are written by ``OrderService.cancel_order`` when a
    channel is gated off (OMS_CANCEL_NOTIFY_VFS / CONTENT_CANCEL_NOTIFY) so
    those flags also block this echo back-fill."""
    logs = session.exec(
        select(WebhookLog).where(
            WebhookLog.direction == WebhookDirection.OUTBOUND,
            WebhookLog.source == source,
            WebhookLog.order_id == order.order_id,
            WebhookLog.event_status.in_(_CANCEL_EVENT_STATUSES),
        )
    ).all()
    if any(
        log.process_status in (WebhookProcessStatus.PROCESSED, WebhookProcessStatus.RECEIVED)
        for log in logs
    ):
        return False
    if any(log.process_status == WebhookProcessStatus.FAILED for log in logs):
        return True
    if any(log.process_status == WebhookProcessStatus.SKIPPED for log in logs):
        return False
    return True


def _redeliver_cancel_notifications(
    session: Session, order: Order, event_id: Optional[str],
) -> List[str]:
    """Guarantee the cancelled event reaches BOTH OMS and VFS unless a
    channel was deliberately skipped by the cancel-path flags: for each
    channel that still needs delivery (not delivered, not deliberately
    skipped — see _cancel_channel_needs_delivery), create an outbound
    WebhookLog and dispatch the notify task. Returns the channels that got
    a fresh delivery (empty list = nothing to deliver)."""
    redelivered: List[str] = []
    oms_status = OMS_STATUS_MAP[OrderStatus.CANCELLED]
    if _cancel_channel_needs_delivery(session, order, "OMS"):
        oms_log = WebhookLog(
            direction=WebhookDirection.OUTBOUND,
            source="OMS",
            order_id=order.order_id,
            source_order_id=order.source_order_id,
            store_order_id=order.store_order_id,
            event_id=event_id,
            event_status="order_cancelled",
            payload={"orderNo": order.order_id, "status": oms_status, "shipments": []},
            process_status=WebhookProcessStatus.RECEIVED,
        )
        session.add(oms_log)
        session.commit()
        session.refresh(oms_log)
        notify_oms.delay(
            webhook_log_id=oms_log.id,
            order_id=order.order_id,
            event_status=oms_status,
            shipments=None,
        )
        redelivered.append("OMS")
    if _cancel_channel_needs_delivery(session, order, "VFS"):
        vfs_log = WebhookLog(
            direction=WebhookDirection.OUTBOUND,
            source="VFS",
            order_id=order.order_id,
            source_order_id=order.source_order_id,
            store_order_id=order.store_order_id,
            event_id=event_id,
            event_status="order_cancelled",
            payload={
                "sourceOrderId": order.source_order_id,
                "status": OrderStatus.CANCELLED.value,
                "shipments": [],
            },
            process_status=WebhookProcessStatus.RECEIVED,
        )
        session.add(vfs_log)
        session.commit()
        session.refresh(vfs_log)
        notify_vfs.delay(
            webhook_log_id=vfs_log.id,
            order_id=order.order_id,
            event_status=OrderStatus.CANCELLED.value,
            shipments=None,
        )
        redelivered.append("VFS")
    if redelivered:
        logger.info(
            "[Webhook] Re-delivered cancel notification for order %s to: %s",
            order.order_id,
            ", ".join(redelivered),
        )
    return redelivered


@router.post("/order-status", response_model=WebhookResponse)
async def receive_order_status(
    request: Request,
    session: Session = Depends(get_session),
    x_qpmn_event_type: Optional[str] = Header(None, alias="x-qpmn-event-type"),
    x_qpmn_event_id: Optional[str] = Header(None, alias="x-qpmn-event-id"),
    x_qpmn_hmac_sha256: Optional[str] = Header(None, alias="x-qpmn-hmac-sha256"),
):
    """
    Receive a QPMN webhook push (order item status change or shipment), per
    docs/【toops接口设计】 - 对外.md §5.

    Each event is delivered as its own request — ``x-qpmn-event-type``
    (§5.3) says which of the two body shapes (§5.4) it is, there's no
    Printful-style bundled envelope.

    Processing order:
    1. Insert an inbound ``webhook_log`` (raw payload + headers).
    2. Verify the ``x-qpmn-hmac-sha256`` signature (result recorded on the log).
    3. Dedup on ``x-qpmn-event-id`` (§5.6) — a retried delivery is acknowledged
       without being reprocessed.
    4. Parse the body per ``x-qpmn-event-type``: ``package_shipped`` (§5.4.2,
       a shipment object), ``order_return_completed`` (§5.4.3, a return
       order), or an ``order_item_*`` event (§5.4.1, an order item).
    5. Look up the order via the body's ``orderId`` and validate the transition.
    6. Update ``orders.status`` and append a log entry.
    7. Create outbound logs (``source=oms`` / ``source=vfs``) and enqueue
       ``notify_oms`` and ``notify_vfs``.
    """
    raw_body = await request.body()
    client = _verify_qpmn_signature(session, raw_body, x_qpmn_hmac_sha256)
    signature_valid = client is not None

    try:
        raw_payload = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError:
        raw_payload = {}

    is_shipped_event = x_qpmn_event_type == "package_shipped"
    is_return_completed_event = x_qpmn_event_type == "order_return_completed"
    order_id_value: Optional[int] = raw_payload.get("orderId")
    item_id_value: Optional[str] = (
        None if (is_shipped_event or is_return_completed_event) else raw_payload.get("id")
    )

    # Insert inbound log (raw payload, unchanged regardless of downstream outcome)
    inbound_log = WebhookLog(
        direction=WebhookDirection.INBOUND,
        source="QPMN",
        order_id="",
        store_order_id=str(order_id_value) if order_id_value is not None else None,
        store_order_item_id=str(item_id_value) if item_id_value is not None else None,
        event_id=x_qpmn_event_id,
        event_status=x_qpmn_event_type,
        payload=raw_payload,
        process_status=WebhookProcessStatus.RECEIVED,
    )
    session.add(inbound_log)
    session.commit()
    session.refresh(inbound_log)

    # Auth failure
    if not signature_valid:
        inbound_log.process_status = WebhookProcessStatus.FAILED
        inbound_log.details = "Invalid or missing x-qpmn-hmac-sha256 signature"
        inbound_log.updated_at = datetime.now(timezone.utc)
        session.add(inbound_log)
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing x-qpmn-hmac-sha256 signature",
        )

    # Idempotency (§5.6): if this event_id already landed on an earlier
    # delivery, acknowledge without reprocessing — QPMN retries on anything
    # that doesn't come back 2xx fast enough, so the same event can arrive
    # more than once.
    if x_qpmn_event_id:
        duplicate = session.exec(
            select(WebhookLog).where(
                WebhookLog.direction == WebhookDirection.INBOUND,
                WebhookLog.source == "QPMN",
                WebhookLog.event_id == x_qpmn_event_id,
                WebhookLog.id != inbound_log.id,
            )
        ).first()
        if duplicate:
            response = WebhookResponse(
                success=True,
                message=f"Duplicate delivery of event_id '{x_qpmn_event_id}', already processed as log #{duplicate.id}",
            )
            inbound_log.process_status = WebhookProcessStatus.SKIPPED
            inbound_log.details = json.dumps(response.model_dump())
            inbound_log.updated_at = datetime.now(timezone.utc)
            session.add(inbound_log)
            session.commit()
            return response

    # x-qpmn-event-type must resolve to a known status; also parses the body
    # into the matching shape (order item vs. shipment) for downstream use.
    effective_status = x_qpmn_event_type
    new_status = EVENT_STATUS_MAP.get(effective_status) if effective_status else None
    if not new_status:
        response = WebhookResponse(success=False, message=f"Unmapped event type: '{effective_status}'")
        inbound_log.process_status = WebhookProcessStatus.SKIPPED
        inbound_log.details = json.dumps(response.model_dump())
        inbound_log.updated_at = datetime.now(timezone.utc)
        session.add(inbound_log)
        session.commit()
        _capture_qpmn_alert("UNMAPPED_EVENT_TYPE", event_type=effective_status)
        return response

    # Parse the body per event type. A malformed body (wrong field types /
    # missing required fields) previously escaped as a bare 500 — answer
    # with the endpoint's success=false convention plus the field-level
    # validation details so the sender (or a manual test) sees the exact
    # problem; the raw payload stays in the inbound log for the audit trail.
    try:
        if is_shipped_event:
            event = QpmnPackageShippedEvent.model_validate(raw_payload)
            shipments_data = [event.model_dump()]
        elif is_return_completed_event:
            event = QpmnReturnCompletedEvent.model_validate(raw_payload)
            shipments_data = None
        else:
            event = QpmnOrderItemEvent.model_validate(raw_payload)
            shipments_data = [s.model_dump() for s in event.shipments] if event.shipments else None
    except ValidationError as exc:
        error_summary = "; ".join(
            f"{'.'.join(str(loc) for loc in err.get('loc') or [])}: {err.get('msg', 'invalid')}"
            for err in exc.errors(include_url=False)
        )
        response = WebhookResponse(
            success=False,
            message=f"Payload validation failed ({x_qpmn_event_type}): {error_summary}"[:1000],
        )
        inbound_log.process_status = WebhookProcessStatus.FAILED
        inbound_log.details = json.dumps(response.model_dump())
        inbound_log.updated_at = datetime.now(timezone.utc)
        session.add(inbound_log)
        session.commit()
        logger.warning(
            "[Webhook] Payload validation failed for '%s' event (order %s): %s",
            x_qpmn_event_type, order_id_value, error_summary,
        )
        _capture_qpmn_alert(
            "INVALID_PAYLOAD", order_id=str(order_id_value) if order_id_value is not None else None,
            event_type=x_qpmn_event_type, error=error_summary,
        )
        return response

    if not order_id_value:
        inbound_log.process_status = WebhookProcessStatus.FAILED
        inbound_log.details = "Missing orderId on event body"
        inbound_log.updated_at = datetime.now(timezone.utc)
        session.add(inbound_log)
        session.commit()
        _capture_qpmn_alert("MISSING_ORDER_ID", event_type=effective_status, item_id=item_id_value)
        return WebhookResponse(success=False, message="Missing orderId on event body")

    order = session.exec(
        select(Order).where(Order.store_order_id == str(order_id_value))
    ).first()

    if not order:
        inbound_log.process_status = WebhookProcessStatus.FAILED
        inbound_log.details = "Order not found"
        inbound_log.updated_at = datetime.now(timezone.utc)
        session.add(inbound_log)
        session.commit()
        _capture_qpmn_alert("ORDER_NOT_FOUND", qpmn_order_id=order_id_value, event_type=effective_status)
        return WebhookResponse(
            success=False,
            message="Order not found",
        )

    inbound_log.order_id = order.order_id
    inbound_log.source_order_id = order.source_order_id

    # Capture the partner order number once: on an order_item_received
    # event for an order whose partner_order_id is still empty, query
    # QPMN's store order detail and persist data.logisticsInfo.orderNumber
    # (see query_qpmn_order). Best-effort — a failure never affects the
    # webhook ack or the status update below; once captured (or on orders
    # already carrying a value) the extra API call is skipped.
    if x_qpmn_event_type == "order_item_received" and not order.partner_order_id:
        try:
            query_result = order_service.query_qpmn_order(order)
            if query_result.get("success"):
                partner_order_number = query_result.get("partner_order_number")
                if partner_order_number:
                    order.partner_order_id = partner_order_number
                    session.add(order)
                    session.commit()
                    logger.info(
                        "[Webhook] Captured partner_order_id '%s' for order %s from QPMN store order detail",
                        partner_order_number,
                        order.order_id,
                    )
        except Exception as exc:
            logger.error(
                "[Webhook] Failed to capture partner_order_id for order %s: %s",
                order.order_id,
                exc,
            )

    # An order_item_* event's `id` must belong to this order; only enforced
    # when we know the order's real item ids (order.store_order_item_ids).
    known_item_ids = order.store_order_item_ids
    if not is_shipped_event and not is_return_completed_event and known_item_ids and event.id not in known_item_ids:
        response = WebhookResponse(
            success=False,
            message=f"Item id '{event.id}' does not belong to order {order.order_id}",
        )
        inbound_log.process_status = WebhookProcessStatus.FAILED
        inbound_log.details = json.dumps(response.model_dump())
        inbound_log.updated_at = datetime.now(timezone.utc)
        session.add(inbound_log)
        session.commit()
        _capture_qpmn_alert(
            "UNKNOWN_ITEM_ID", order.order_id,
            item_id=event.id, event_type=effective_status,
        )
        return response

    # Parallel cards are still created and pushed to QPMN even when their
    # base card is already cancelled (find_parallel_card_parent resolves
    # the CURRENT base — live version first, soft-deleted rows invisible)
    # — cancelling on arrival would skip QPMN ever seeing the item, so
    # instead this waits for QPMN's order_item_received confirmation and
    # auto-cancels then.
    if (
        effective_status == "order_item_received"
        and order.type == OrderType.PARALLEL_CARD
        and order.status not in NON_CANCELLABLE_STATUSES
    ):
        base_card = order_service.find_parallel_card_parent(
            session, order.source_order_id, store_id=order.store_id
        )
        if base_card and base_card.status == OrderStatus.CANCELLED:
            try:
                order_service.cancel_order(session, order)
            except Exception as exc:
                logger.error(
                    "[Webhook] Auto-cancel failed for parallel card %s (base %s cancelled): %s",
                    order.order_id, base_card.order_id, exc,
                )
                _capture_qpmn_alert(
                    "PARALLEL_CARD_AUTO_CANCEL_FAILED", order.order_id,
                    base_order_id=base_card.order_id, error=str(exc),
                )
            else:
                response = WebhookResponse(
                    success=True,
                    message=f"Parallel card auto-cancelled: base card {base_card.source_order_id} already cancelled",
                )
                inbound_log.process_status = WebhookProcessStatus.PROCESSED
                inbound_log.details = json.dumps(response.model_dump())
                inbound_log.updated_at = datetime.now(timezone.utc)
                session.add(inbound_log)
                session.commit()
                return response
        elif base_card and base_card.status in (
            OrderStatus.RETURNING, OrderStatus.RETURN_COMPLETED,
        ):
            # A parallel card created AFTER its base card entered the return
            # flow (return request accepted / return completed) missed the
            # return-request trigger in return_order — cancel it the same
            # way here, once QPMN has confirmed receipt of the item.
            # cancel_parallel_cards_of_base re-checks every active
            # parallel card of the base (idempotent) and applies the
            # return-flow notification rules: no VFS/OMS postback, only the
            # return_rework notification-group email.
            try:
                order_service.cancel_parallel_cards_of_base(session, base_card)
            except Exception as exc:
                logger.error(
                    "[Webhook] Auto-cancel failed for parallel card %s (base %s in return flow '%s'): %s",
                    order.order_id, base_card.order_id, base_card.status.value, exc,
                )
                _capture_qpmn_alert(
                    "PARALLEL_CARD_RETURN_AUTO_CANCEL_FAILED", order.order_id,
                    base_order_id=base_card.order_id,
                    base_status=base_card.status.value,
                    error=str(exc),
                )
            else:
                if order.status == OrderStatus.CANCELLED:
                    response = WebhookResponse(
                        success=True,
                        message=(
                            f"Parallel card auto-cancelled: base card "
                            f"{base_card.source_order_id} is in the return flow "
                            f"({base_card.status.value})"
                        ),
                    )
                    inbound_log.process_status = WebhookProcessStatus.PROCESSED
                    inbound_log.details = json.dumps(response.model_dump())
                    inbound_log.updated_at = datetime.now(timezone.utc)
                    session.add(inbound_log)
                    session.commit()
                    return response
                # Not cancelled (per-card failure / skip already alerted
                # inside cancel_parallel_cards_of_base) — fall through
                # to the regular event handling.

    # OMS/VFS-initiated cancels already set this to CANCELLED; QPMN's echo
    # confirming it is a harmless duplicate transition. Cancel notification
    # delivery is decided by whether each channel already received one
    # (delivered or in-flight), NOT by the transition: re-deliver to any
    # channel that has not been notified yet (e.g. the cancel path skipped
    # it, or its notification retries were exhausted).
    if order.status == OrderStatus.CANCELLED and new_status == OrderStatus.CANCELLED:
        redelivered = _redeliver_cancel_notifications(session, order, x_qpmn_event_id)
        response = WebhookResponse(
            success=True,
            message=(
                "Order already cancelled; cancel notification re-delivered to: "
                + ", ".join(redelivered)
                if redelivered
                else "Order already cancelled; order_item_canceled echo ignored "
                     "(notifications already sent)"
            ),
        )
        inbound_log.process_status = (
            WebhookProcessStatus.PROCESSED if redelivered else WebhookProcessStatus.SKIPPED
        )
        inbound_log.details = json.dumps(response.model_dump())
        inbound_log.updated_at = datetime.now(timezone.utc)
        session.add(inbound_log)
        session.commit()
        return response

    if not can_transition(order.status, new_status):
        if not is_shipped_event and not is_return_completed_event and is_item_event_superseded(order.status, new_status):
            # TI-65: a superseded order_item_produced still represents a real
            # component finishing — record it and notify OMS "printed" for
            # this component, even though the order itself already moved on
            # (via another item). May also complete the order to PRODUCED if
            # this was the last outstanding item.
            if effective_status == "order_item_produced":
                _notify_component_printed(session, order, event.id, x_qpmn_event_id)
                _record_produced_item_and_maybe_complete(session, order, event.id, x_qpmn_event_id)

            response = WebhookResponse(
                success=True,
                message=f"Item status recorded; order already at '{order.status.value}', not moved back to '{new_status.value}'",
            )
            inbound_log.process_status = WebhookProcessStatus.SKIPPED
            inbound_log.details = json.dumps(response.model_dump())
            inbound_log.updated_at = datetime.now(timezone.utc)
            session.add(inbound_log)
            session.commit()
            return response

        response = WebhookResponse(
            success=False,
            message=f"Invalid transition: {order.status.value} -> {new_status.value}",
        )
        inbound_log.process_status = WebhookProcessStatus.SKIPPED
        inbound_log.details = json.dumps(response.model_dump())
        inbound_log.updated_at = datetime.now(timezone.utc)
        session.add(inbound_log)
        session.commit()
        _capture_qpmn_alert(
            "INVALID_TRANSITION", order.order_id,
            from_status=order.status.value, to_status=new_status.value,
        )
        return response

    # Update order status + append log
    webhook_msg = f"Status updated to {new_status.value} via QPMN webhook"
    from_status, level = record_status_change(
        order, new_status, "qpmn_status_webhook", webhook_msg,
        worker="webhook_handler", extra={"event_status": effective_status},
    )
    session.add(order)
    session.commit()

    # QPMN-initiated cancellation of a BASE card (order_item_canceled with
    # no prior local cancel — the echo of an OMS/VFS-initiated cancel takes
    # the "already cancelled" short-circuit above, where the endpoint has
    # already cascaded): cascade to the base's not-yet-shipped parallel
    # cards, same rules as the OMS/VFS cancel endpoints (non-blocking, no
    # VFS/OMS postback for the cards, return_rework email only).
    if new_status == OrderStatus.CANCELLED and order.type == OrderType.BASE_CARD:
        try:
            order_service.cancel_parallel_cards_of_base(session, order, trigger="cancel")
        except Exception as exc:
            logger.error(
                "[Webhook] Parallel card cascade failed after QPMN-initiated "
                "cancel of base card %s: %s",
                order.order_id, exc,
            )
            _capture_qpmn_alert(
                "PARALLEL_CARD_AUTO_CANCEL_FAILED", order.order_id,
                base_order_id=order.order_id, error=str(exc),
            )

    # Persist shipment tracking info for package_shipped events — a real,
    # queryable record instead of leaving it only inside webhook_logs.payload.
    # Written BEFORE the email dispatch below: the rework shipped
    # notification reads these rows, and the async Celery task must not
    # race the INSERT.
    if is_shipped_event:
        ship_date_dt = None
        if event.shipDate is not None:
            ship_date_dt = datetime.fromtimestamp(event.shipDate / 1000, tz=timezone.utc)
        shipment_record = OrderShipment(
            order_id=order.order_id,
            store_order_id=order.store_order_id,
            qpmn_shipment_id=str(event.id) if event.id is not None else None,
            tracking_number=event.trackingNumber,
            tracking_url=event.trackingUrl,
            carrier=event.company,
            ship_date=ship_date_dt,
            items=[i.model_dump() for i in event.items] if event.items else None,
        )
        session.add(shipment_record)
        session.commit()

    enqueue_status_change_email(session, order, from_status, new_status, level, webhook_msg)

    # Mark inbound log as processed
    response = WebhookResponse(success=True, message=f"Status updated to '{new_status.value}'")
    inbound_log.process_status = WebhookProcessStatus.PROCESSED
    inbound_log.details = json.dumps(response.model_dump())
    inbound_log.updated_at = datetime.now(timezone.utc)
    session.add(inbound_log)
    session.commit()

    # TI-92: QPMN's own cancel event is named "order_item_canceled" (item
    # level, single L); OMS/VFS-initiated cancels log "order_cancelled"
    # (order level, double L — see cancel_order/_redeliver_cancel_notifications).
    # Normalize outbound logging to "order_cancelled" regardless of who
    # triggered it, so Webhook History shows one name per status.
    outbound_event_status = "order_cancelled" if new_status == OrderStatus.CANCELLED else effective_status

    # Create outbound log (source=oms) + enqueue notify_oms
    oms_status = OMS_STATUS_MAP[new_status]
    oms_outbound_log = WebhookLog(
        direction=WebhookDirection.OUTBOUND,
        source="OMS",
        order_id=order.order_id,
        source_order_id=order.source_order_id,
        store_order_id=order.store_order_id,
        store_order_item_id=str(item_id_value) if item_id_value is not None else None,
        event_id=x_qpmn_event_id,
        event_status=outbound_event_status,
        payload={
            "orderNo": order.order_id,
            "status": oms_status,
            "shipments": shipments_data or [],
        },
        process_status=WebhookProcessStatus.RECEIVED,
    )
    session.add(oms_outbound_log)
    session.commit()
    session.refresh(oms_outbound_log)

    notify_oms.delay(
        webhook_log_id=oms_outbound_log.id,
        order_id=order.order_id,
        event_status=oms_status,
        shipments=shipments_data,
    )

    # Outbound log (source=vfs) + enqueue notify_vfs (SiteFlow-style postback) —
    # VFS isn't part of the return flow, so RETURNING/RETURN_COMPLETED are
    # never pushed to it (it still sees the pre-return "shipped" state if it
    # queries, via _EXTERNAL_STATUS_MAP).
    if new_status not in (OrderStatus.RETURNING, OrderStatus.RETURN_COMPLETED):
        vfs_outbound_log = WebhookLog(
            direction=WebhookDirection.OUTBOUND,
            source="VFS",
            order_id=order.order_id,
            source_order_id=order.source_order_id,
            store_order_id=order.store_order_id,
            store_order_item_id=str(item_id_value) if item_id_value is not None else None,
            event_id=x_qpmn_event_id,
            event_status=outbound_event_status,
            payload={
                "sourceOrderId": order.source_order_id,
                "status": new_status.value,
                "shipments": shipments_data or [],
            },
            process_status=WebhookProcessStatus.RECEIVED,
        )
        session.add(vfs_outbound_log)
        session.commit()
        session.refresh(vfs_outbound_log)

        notify_vfs.delay(
            webhook_log_id=vfs_outbound_log.id,
            order_id=order.order_id,
            event_status=new_status.value,
            shipments=shipments_data,
        )

    # TI-65: record this (first) produced item too, and complete straight to
    # PRODUCED if the order only ever had one item. Done last (after the
    # "printed" notifications above) and with its own notify delay, so a
    # single-item order's OMS/VFS "printed" push always lands — and is seen
    # as printed — before OMS's "produced" push for the same event.
    if effective_status == "order_item_produced":
        _record_produced_item_and_maybe_complete(session, order, event.id, x_qpmn_event_id)

    return response
