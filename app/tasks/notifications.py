"""Outbound notification Celery tasks."""
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any

from sqlmodel import Session, select

from app.core.celery import celery_app
from app.core.config import settings
from app.core.database import engine
from app.core.rabbitmq import QUEUE_ORDER_NOTIFYING
from app.core.sentry_alerts import ALERTS, capture_integration_alert
from app.models.address import Address, AddressType
from app.models.client import Client
from app.models.notification import (
    NotificationEmailLog,
    NotificationLevel,
    RETURN_REWORK_CATEGORY,
)
from app.models.order import Order, OrderStatus, OrderType
from app.models.shipment import OrderShipment
from app.models.webhook_log import WebhookDirection, WebhookLog, WebhookProcessStatus
from app.services.email import email_service
from app.services.email_templates import (
    render_order_status_email,
    render_return_request_email,
)
from app.services.oms import oms_service
from app.services.order_notifications import resolve_notification_recipients
from app.services.vfs import vfs_service
from app.tasks.orders import _exponential_backoff

logger = logging.getLogger(__name__)

# Beijing time (UTC+8) for the emails' "Occurred At" display — Asia/Shanghai
# has no daylight saving, so a fixed offset is exact year-round.
_BEIJING_TZ = timezone(timedelta(hours=8))

# Action reminder carried on parallel-card cancel emails (return_rework
# category rows with to_status=cancelled on a PARALLEL_CARD order): the
# physical special cards are already with Topps, so the after-sales team
# must coordinate with Topps customer service about the packages.
_PARALLEL_CARD_CANCEL_REMINDER = (
    "Please contact Topps customer service to handle the special card "
    "packages that have already been received."
)

# Action reminder carried on the parallel-card refund alert emails
# (return_rework category rows with to_status=refunded on a PARALLEL_CARD
# order): the base card was refunded, so a human (Topps Now customer
# service) must decide whether the parallel card's shipment should be
# stopped — the email's red "Cancel Shipment" button links to the parallel
# card's order page for the confirmation.
_PARALLEL_CARD_REFUND_REMINDER = (
    "The base card order of this parallel card has been refunded. Please "
    "contact Topps Now customer service to confirm whether the shipment "
    "should be stopped before the package leaves."
)


def _latest_return_request(order: Order) -> Optional[Dict[str, Any]]:
    """The return_request payload stored on the newest order_return_requested
    log entry (written by OrderService.return_order), or None when the order
    has no recorded return request (e.g. a simulated transition)."""
    for entry in reversed(order.logs or []):
        if entry.get("action") == "order_return_requested" and entry.get("return_request"):
            payload = entry.get("return_request")
            return payload if isinstance(payload, dict) else None
    return None


def _delivery_address_dict(session: Session, order: Order) -> Optional[Dict[str, Any]]:
    """The order's stored delivery address as a flat dict for the return
    request email, or None when no delivery row exists."""
    addr = session.exec(
        select(Address).where(
            Address.order_id == order.order_id,
            Address.type == AddressType.DELIVERY,
        )
    ).first()
    if not addr:
        return None
    return {
        "name": " ".join(p for p in (addr.first_name, addr.last_name) if p),
        "address1": addr.address1,
        "address2": addr.address2,
        "city": addr.city,
        "state": addr.state,
        "country": addr.country,
        "postcode": addr.postcode,
        "phone": addr.phone,
        "email": addr.email,
    }


def _capture_notify_alert(channel: str, alert_key: str, order_id: Optional[str] = None, **format_args) -> None:
    """Capture a notify_oms/notify_vfs failure to Sentry.

    ``channel`` ("oms"/"vfs") plus ``failure_type`` (embedded in the alert
    definition) lets alert rules target either postback channel independently.
    """
    capture_integration_alert(
        ALERTS[channel][alert_key], order_id=order_id,
        format_args={"order_id": order_id, **format_args},
        order_queue=QUEUE_ORDER_NOTIFYING, channel=channel,
    )


# Per-item QPMN events: one outbound notification per line item is
# legitimate (the dedup key gains store_order_item_id for these), so
# repeats of the SAME item are skipped while other items still deliver.
_MULTI_ITEM_EVENT_STATUSES = {"order_item_audited", "order_item_produced"}


def _skip_duplicate_outbound(session: Session, log: WebhookLog, source: str) -> bool:
    """Outbound dedup (business rule): for one order, each channel (OMS /
    VFS) receives any given event at most ONCE — once an earlier outbound
    row with the same (source, order_id, event_status) is ``processed``,
    later duplicates (repeated QPMN events, manual re-triggers) are
    ``skipped`` instead of re-sent.

    ``order_item_audited`` / ``order_item_produced`` fire once per QPMN
    line item — for those the dedup key additionally matches
    ``store_order_item_id``, so every item's event is delivered exactly
    once and only repeats of the SAME item are skipped.

    Only ``processed`` rows block: a failed or still-retrying send never
    suppresses a later attempt (the Celery retry path re-enters with the
    same log row, which is not ``processed``). The cancel-notification
    redelivery logic only re-sends to channels that were never notified,
    so it stays consistent with this filter.

    Marks the current log ``skipped`` and returns True when a duplicate is
    found; returns False (untouched) otherwise."""
    query = select(WebhookLog).where(
        WebhookLog.direction == WebhookDirection.OUTBOUND,
        WebhookLog.source == source,
        WebhookLog.order_id == log.order_id,
        WebhookLog.event_status == log.event_status,
        WebhookLog.process_status == WebhookProcessStatus.PROCESSED,
    )
    if log.event_status in _MULTI_ITEM_EVENT_STATUSES:
        query = query.where(WebhookLog.store_order_item_id == log.store_order_item_id)
    duplicate_of = session.exec(query).first()
    if not duplicate_of:
        return False
    log.process_status = WebhookProcessStatus.SKIPPED
    log.details = (
        f"Duplicate outbound event '{log.event_status}' for order "
        f"{log.order_id}: already delivered (log {duplicate_of.id})"
    )
    log.updated_at = datetime.now(timezone.utc)
    session.add(log)
    session.commit()
    logger.info(
        "[Celery] %s notify skipped for order %s: event '%s' already "
        "delivered (log %s)",
        source, log.order_id, log.event_status, duplicate_of.id,
    )
    return True


@celery_app.task(
    name="tasks.notifications.notify_oms",
    queue=QUEUE_ORDER_NOTIFYING,
)
def notify_oms(
    webhook_log_id: int,
    order_id: str,
    event_status: str,
    shipments: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """
    Notify OMS of an order status update via API-002 (HUB4 transport).

    Duplicate suppression: once the same (order, OMS channel, event) has
    been delivered successfully, later identical outbound rows are marked
    ``skipped`` (see ``_skip_duplicate_outbound``).

    Success → mark the outbound log ``processed``.
    4xx / business error → mark ``failed`` (no retry).
    5xx / network error → exponential backoff retry, up to
    ``OMS_NOTIFY_RETRY_COUNT`` attempts; once exhausted the ``WebhookLog``
    is left ``failed``. Whether the *order* itself should also transition
    to FAILED at that point is unconfirmed with Ivan — not wired up here,
    see docs/order-gateway-oms-todo.md.
    """
    logger.info(
        "[Celery] notify_oms: log_id=%s order_id=%s status=%s",
        webhook_log_id,
        order_id,
        event_status,
    )

    try:
        with Session(engine) as session:
            log = session.exec(
                select(WebhookLog).where(WebhookLog.id == webhook_log_id)
            ).first()
            if not log:
                logger.error("[Celery] WebhookLog not found: %s", webhook_log_id)
                return False

            order = session.exec(
                select(Order).where(Order.order_id == order_id)
            ).first()
            if not order:
                logger.error("[Celery] Order not found: %s", order_id)
                log.process_status = WebhookProcessStatus.FAILED
                log.details = "Order not found"
                log.updated_at = datetime.now(timezone.utc)
                session.add(log)
                session.commit()
                _capture_notify_alert("oms", "ORDER_NOT_FOUND", order_id, webhook_log_id=webhook_log_id)
                return False

            # Rework orders never notify OMS (business rule): every status
            # change of a rework — dataready, QPMN webhook echoes, cancel
            # redelivery, anything — stops here, with the outbound log left
            # as a SKIPPED audit trail. This guard sits in the task (the
            # single funnel every OMS dispatch goes through), so no caller
            # needs its own check.
            if order.type == OrderType.REWORK:
                log.process_status = WebhookProcessStatus.SKIPPED
                log.details = "Rework orders never notify OMS"
                log.updated_at = datetime.now(timezone.utc)
                session.add(log)
                session.commit()
                logger.info("[Celery] OMS notify skipped for rework order %s", order_id)
                return True

            # One delivery per (order, channel, event) — later duplicates
            # are skipped (see _skip_duplicate_outbound).
            if _skip_duplicate_outbound(session, log, "OMS"):
                return True

            result = oms_service.update_order_status(
                order=order,
                event_status=event_status,
                status_desc=event_status,
                shipments=shipments,
            )

            if result.get("request_payload") is not None:
                log.payload = result.get("request_payload")

            if result.get("success"):
                log.process_status = WebhookProcessStatus.PROCESSED
                log.details = json.dumps(result.get("response")) if result.get("response") is not None else None
                log.updated_at = datetime.now(timezone.utc)
                session.add(log)
                session.commit()
                logger.info("[Celery] OMS notified for order %s", order_id)
                return True

            # Non-retryable failure (4xx, business error, not configured)
            log.process_status = WebhookProcessStatus.FAILED
            log.details = json.dumps({
                "errorCode": result.get("error_code"),
                "errorMsg": result.get("message", "OMS returned failure"),
            })
            log.updated_at = datetime.now(timezone.utc)
            session.add(log)
            session.commit()
            logger.warning("[Celery] OMS business error for order %s: %s", order_id, result)
            _capture_notify_alert("oms", "REJECTED", order_id, error_message=result.get('message', 'OMS returned failure'))
            return False

    except Exception as e:
        logger.error(
            "[Celery] notify_oms failed for log %s: %s",
            webhook_log_id,
            e,
            exc_info=True,
        )
        try:
            with Session(engine) as session:
                log = session.exec(
                    select(WebhookLog).where(WebhookLog.id == webhook_log_id)
                ).first()
                if not log:
                    return True

                retry_count = log.retry_count or 0
                max_retries = settings.OMS_NOTIFY_RETRY_COUNT
                base_delay = settings.OMS_NOTIFY_RETRY_COUNTDOWN
                max_delay = settings.OMS_NOTIFY_RETRY_MAX_COUNTDOWN

                if retry_count < max_retries:
                    countdown = _exponential_backoff(base_delay, retry_count, max_delay)
                    log.retry_count = retry_count + 1
                    log.details = str(e)[:512]
                    log.updated_at = datetime.now(timezone.utc)
                    session.add(log)
                    session.commit()
                    logger.warning(
                        "[Celery] notify_oms failed for order %s (attempt %s/%s), retrying in %ss",
                        order_id, retry_count + 1, max_retries, countdown,
                    )
                    if retry_count == 0:
                        _capture_notify_alert("oms", "RETRY", order_id, exc=e)
                    notify_oms.apply_async(
                        args=[webhook_log_id, order_id, event_status, shipments],
                        countdown=countdown,
                    )
                    return True

                log.process_status = WebhookProcessStatus.FAILED
                log.details = str(e)[:512]
                log.updated_at = datetime.now(timezone.utc)
                session.add(log)
                session.commit()
                logger.error(
                    "[Celery] notify_oms exhausted %s retries for order %s", max_retries, order_id,
                )
                _capture_notify_alert("oms", "RETRY_EXHAUSTED", order_id, max_retries=max_retries, exc=e)
                return False
        except Exception as log_err:
            logger.error("[Celery] Failed to update webhook log: %s", log_err)
            return False


@celery_app.task(
    name="tasks.notifications.notify_vfs",
    queue=QUEUE_ORDER_NOTIFYING,
)
def notify_vfs(
    webhook_log_id: int,
    order_id: str,
    event_status: str,
    shipments: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """
    Notify VFS of an order status update via the postback webhook.

    Duplicate suppression: once the same (order, VFS channel, event) has
    been delivered successfully, later identical outbound rows are marked
    ``skipped`` (see ``_skip_duplicate_outbound``).

    Success → mark the outbound log ``processed``.
    4xx / business error → mark ``failed`` (no retry).
    5xx / network error → exponential backoff retry, up to
    ``VFS_NOTIFY_RETRY_COUNT`` attempts; once exhausted the ``WebhookLog``
    is left ``failed``. Whether the *order* itself should also transition
    to FAILED at that point is unconfirmed with Ivan — not wired up here,
    see docs/order-gateway-oms-todo.md.
    """
    logger.info(
        "[Celery] notify_vfs: log_id=%s order_id=%s status=%s",
        webhook_log_id,
        order_id,
        event_status,
    )

    try:
        with Session(engine) as session:
            log = session.exec(
                select(WebhookLog).where(WebhookLog.id == webhook_log_id)
            ).first()
            if not log:
                logger.error("[Celery] WebhookLog not found: %s", webhook_log_id)
                return False

            order = session.exec(
                select(Order).where(Order.order_id == order_id)
            ).first()
            if not order:
                logger.error("[Celery] Order not found: %s", order_id)
                log.process_status = WebhookProcessStatus.FAILED
                log.details = "Order not found"
                log.updated_at = datetime.now(timezone.utc)
                session.add(log)
                session.commit()
                _capture_notify_alert("vfs", "ORDER_NOT_FOUND", order_id, webhook_log_id=webhook_log_id)
                return False

            # Rework orders never notify VFS (business rule): every status
            # change of a rework stops here, with the outbound log left as
            # a SKIPPED audit trail. This guard sits in the task (the single
            # funnel every VFS dispatch goes through), so no caller needs
            # its own check — and the SKIPPED marker also keeps the cancel
            # redelivery logic from ever resurrecting it.
            if order.type == OrderType.REWORK:
                log.process_status = WebhookProcessStatus.SKIPPED
                log.details = "Rework orders never notify VFS"
                log.updated_at = datetime.now(timezone.utc)
                session.add(log)
                session.commit()
                logger.info("[Celery] VFS notify skipped for rework order %s", order_id)
                return True

            # The VFS postback carries ONLY the shipped status (business
            # rule): VFS tracks delivery on its side, keyed on the creation
            # response's _id — intermediate production statuses and
            # cancellations are not its concern. Same guard pattern as the
            # rework rule above: the outbound log is left as a SKIPPED
            # audit trail, and the SKIPPED marker keeps the cancel
            # redelivery logic from ever resurrecting it.
            if event_status != OrderStatus.SHIPPED.value:
                log.process_status = WebhookProcessStatus.SKIPPED
                log.details = (
                    f"VFS postback only carries 'shipped' "
                    f"(got '{event_status}')"
                )
                log.updated_at = datetime.now(timezone.utc)
                session.add(log)
                session.commit()
                logger.info(
                    "[Celery] VFS notify skipped for order %s: only 'shipped' "
                    "is postbacked (got '%s')",
                    order_id, event_status,
                )
                return True

            # One delivery per (order, channel, event) — later duplicates
            # are skipped (see _skip_duplicate_outbound).
            if _skip_duplicate_outbound(session, log, "VFS"):
                return True

            result = vfs_service.send_status_postback(
                order=order,
                event_status=event_status,
                shipments=shipments,
            )

            if result.get("request_payload") is not None:
                log.payload = result.get("request_payload")

            if result.get("success"):
                log.process_status = WebhookProcessStatus.PROCESSED
                log.details = json.dumps(result.get("response")) if result.get("response") is not None else None
                log.updated_at = datetime.now(timezone.utc)
                session.add(log)
                session.commit()
                logger.info("[Celery] VFS notified for order %s", order_id)
                return True

            # Non-retryable failure (4xx, business error, not configured)
            log.process_status = WebhookProcessStatus.FAILED
            log.details = json.dumps({
                "errorCode": result.get("error_code"),
                "errorMsg": result.get("message", "VFS postback failed"),
            })
            log.updated_at = datetime.now(timezone.utc)
            session.add(log)
            session.commit()
            logger.warning("[Celery] VFS postback error for order %s: %s", order_id, result)
            _capture_notify_alert("vfs", "REJECTED", order_id, error_message=result.get('message', 'VFS postback failed'))
            return False

    except Exception as e:
        logger.error(
            "[Celery] notify_vfs failed for log %s: %s",
            webhook_log_id,
            e,
            exc_info=True,
        )
        try:
            with Session(engine) as session:
                log = session.exec(
                    select(WebhookLog).where(WebhookLog.id == webhook_log_id)
                ).first()
                if not log:
                    return True

                retry_count = log.retry_count or 0
                max_retries = settings.VFS_NOTIFY_RETRY_COUNT
                base_delay = settings.VFS_NOTIFY_RETRY_COUNTDOWN
                max_delay = settings.VFS_NOTIFY_RETRY_MAX_COUNTDOWN

                if retry_count < max_retries:
                    countdown = _exponential_backoff(base_delay, retry_count, max_delay)
                    log.retry_count = retry_count + 1
                    log.details = str(e)[:512]
                    log.updated_at = datetime.now(timezone.utc)
                    session.add(log)
                    session.commit()
                    logger.warning(
                        "[Celery] notify_vfs failed for order %s (attempt %s/%s), retrying in %ss",
                        order_id, retry_count + 1, max_retries, countdown,
                    )
                    if retry_count == 0:
                        _capture_notify_alert("vfs", "RETRY", order_id, exc=e)
                    notify_vfs.apply_async(
                        args=[webhook_log_id, order_id, event_status, shipments],
                        countdown=countdown,
                    )
                    return True

                log.process_status = WebhookProcessStatus.FAILED
                log.details = str(e)[:512]
                log.updated_at = datetime.now(timezone.utc)
                session.add(log)
                session.commit()
                logger.error(
                    "[Celery] notify_vfs exhausted %s retries for order %s", max_retries, order_id,
                )
                _capture_notify_alert("vfs", "RETRY_EXHAUSTED", order_id, max_retries=max_retries, exc=e)
                return False
        except Exception as log_err:
            logger.error("[Celery] Failed to update webhook log: %s", log_err)
            return False


def _retry_or_fail_email(session: Session, nlog: NotificationEmailLog, reason: str) -> bool:
    """Retry a failed NotificationEmailLog send with exponential backoff, or
    mark it FAILED once EMAIL_NOTIFY_RETRY_COUNT attempts are exhausted.

    Mirrors the retry bookkeeping of notify_oms/notify_vfs (retry_count on the
    log row + manual apply_async) — email_service.send_email never raises,
    so both the send-failure and exception paths funnel through here.
    """
    retry_count = nlog.retry_count or 0
    max_retries = settings.EMAIL_NOTIFY_RETRY_COUNT
    base_delay = settings.EMAIL_NOTIFY_RETRY_COUNTDOWN
    max_delay = settings.EMAIL_NOTIFY_RETRY_MAX_COUNTDOWN

    if retry_count < max_retries:
        countdown = _exponential_backoff(base_delay, retry_count, max_delay)
        nlog.retry_count = retry_count + 1
        nlog.details = reason[:512]
        nlog.updated_at = datetime.now(timezone.utc)
        session.add(nlog)
        session.commit()
        logger.warning(
            "[Celery] notify_order_status_email failed for log %s (attempt %s/%s), retrying in %ss",
            nlog.id, retry_count + 1, max_retries, countdown,
        )
        notify_order_status_email.apply_async(args=[nlog.id], countdown=countdown)
        return True

    nlog.process_status = WebhookProcessStatus.FAILED
    nlog.details = reason[:512]
    nlog.updated_at = datetime.now(timezone.utc)
    session.add(nlog)
    session.commit()
    logger.error(
        "[Celery] notify_order_status_email exhausted %s retries for log %s",
        max_retries, nlog.id,
    )
    return False


@celery_app.task(
    name="tasks.notifications.notify_order_status_email",
    queue=QUEUE_ORDER_NOTIFYING,
)
def notify_order_status_email(log_id: int) -> bool:
    """
    Send the order status change notification email.

    Recipients are resolved from the client's ``notification_config`` by the
    log row's routing key — its ``category`` for type-based rows (e.g.
    ``return_rework``: return requests/completions and rework order status
    changes, subject tagged ``[RETURN]``/``[REWORK]``) or its ``level`` for
    standard level-based rows — and one email per address is sent via
    SendGrid:

    - Key disabled / unconfigured / no addresses -> log ``skipped``.
    - SENDGRID_API_KEY missing -> ``skipped`` (retrying cannot fix it).
    - All sends succeed -> ``processed``.
    - Any send fails -> exponential backoff retry up to
      ``EMAIL_NOTIFY_RETRY_COUNT`` attempts, then ``failed``. A retried run
      re-sends to every recipient (email_service has no per-address idempotency)
      — for WARNING/ERROR alerts a duplicate is preferable to a lost one.
    """
    logger.info("[Celery] notify_order_status_email: log_id=%s", log_id)

    try:
        with Session(engine) as session:
            nlog = session.exec(
                select(NotificationEmailLog).where(NotificationEmailLog.id == log_id)
            ).first()
            if not nlog:
                logger.error("[Celery] NotificationEmailLog not found: %s", log_id)
                return False

            # The order/store data lives on the log row itself; the order is
            # read for the store fallback (deleted orders still notify), the
            # cooling-off duration snapshot on COOLING_OFF entries, and the
            # detailed return-flow email below.
            is_return_flow = (
                nlog.category == RETURN_REWORK_CATEGORY
                and nlog.to_status in (
                    OrderStatus.RETURNING.value,
                    OrderStatus.RETURN_COMPLETED.value,
                )
            )
            # A category row for a CANCELLED transition needs the order to
            # pick the right subject prefix: [RETURN] for a parallel card
            # cancelled by its base card's return request, [REWORK] for a
            # rework order's own cancellation.
            is_cancel_category_row = (
                nlog.category == RETURN_REWORK_CATEGORY
                and nlog.to_status == OrderStatus.CANCELLED.value
            )
            # A refund alert row (parallel card of a refunded base card):
            # needs the order to confirm the PARALLEL_CARD type before
            # rendering the Topps Now reminder + Cancel Shipment button.
            is_parallel_card_refund_alert = (
                nlog.category == RETURN_REWORK_CATEGORY
                and nlog.to_status == OrderStatus.REFUNDED.value
            )
            store_id = nlog.store_id
            order = None
            need_order = bool(nlog.order_id) and (
                not store_id
                or nlog.to_status == OrderStatus.COOLING_OFF.value
                or is_return_flow
                or is_cancel_category_row
                or is_parallel_card_refund_alert
            )
            if need_order:
                order = session.exec(
                    select(Order).where(Order.order_id == nlog.order_id)
                ).first()
                if not store_id:
                    store_id = order.store_id if order else None

            client = None
            if store_id:
                client = session.exec(
                    select(Client).where(Client.store_id == store_id)
                ).first()

            # Routing key: the notification type for type-based rows
            # (return_rework), the level for standard level-based rows.
            routing_key = nlog.category or nlog.level
            level = NotificationLevel(nlog.level)
            recipients = resolve_notification_recipients(
                client.notification_config if client else None, routing_key,
            )
            nlog.recipients = recipients

            if not recipients:
                nlog.process_status = WebhookProcessStatus.SKIPPED
                nlog.details = (
                    f"Type '{routing_key}' not enabled for store '{store_id}' "
                    f"(no client config or no recipients)"
                )
                nlog.updated_at = datetime.now(timezone.utc)
                session.add(nlog)
                session.commit()
                logger.info(
                    "[Celery] Status email skipped for log %s (type '%s' disabled for store '%s')",
                    log_id, routing_key, store_id,
                )
                return True

            if not email_service.is_configured():
                nlog.process_status = WebhookProcessStatus.SKIPPED
                nlog.details = "SENDGRID_API_KEY is not configured"
                nlog.updated_at = datetime.now(timezone.utc)
                session.add(nlog)
                session.commit()
                logger.error("[Celery] SENDGRID_API_KEY not configured; cannot send status email for log %s", log_id)
                return False

            # "View Details" button target — only when the admin panel base
            # URL is configured; the path uses the internal order_id the admin
            # console routes on.
            view_url = ""
            if nlog.order_id and settings.ADMIN_BASE_URL:
                view_url = (
                    f"{settings.ADMIN_BASE_URL.rstrip('/')}/admin/orders/show/{nlog.order_id}"
                )

            # Parallel-card refund alert rows swap the neutral "View Details"
            # button for a red "Cancel Shipment" button linking to the same
            # parallel-card order page — the recipient opens the page and
            # confirms the cancellation there (view_url is blanked so the
            # same link is not rendered as two buttons). The subject also
            # switches from the generic status-change form to a dedicated
            # wording naming the parallel card and its refunded parent.
            refund_action_label = ""
            refund_action_url = ""
            refund_subject_override = ""
            if (
                is_parallel_card_refund_alert
                and order
                and order.type == OrderType.PARALLEL_CARD
            ):
                refund_display_id = nlog.source_order_id or nlog.order_id or ""
                refund_subject_override = (
                    f"[REFUND] Parallel Card Order [{refund_display_id}] "
                    f"Parent Order has been refunded."
                )
                if view_url:
                    refund_action_label = "Cancel Shipment"
                    refund_action_url = view_url
                    view_url = ""

            # Type-based rows (return_rework) tag the subject so recipients
            # can filter after-sales mail: [RETURN] for return-flow
            # transitions and return-triggered parallel-card cancels,
            # [REFUND] for parallel-card refund alerts, [REWORK] for
            # rework-order status changes. The severity level token is kept
            # either way.
            subject_prefix = ""
            if nlog.category:
                if nlog.to_status == OrderStatus.REFUNDED.value:
                    subject_prefix = "[REFUND] "
                elif nlog.to_status in (
                    OrderStatus.RETURNING.value,
                    OrderStatus.RETURN_COMPLETED.value,
                ):
                    subject_prefix = "[RETURN] "
                elif is_cancel_category_row:
                    subject_prefix = (
                        "[RETURN] "
                        if order and order.type == OrderType.PARALLEL_CARD
                        else "[REWORK] "
                    )
                else:
                    subject_prefix = "[REWORK] "

            # Occurred-at shown in Beijing time (UTC+8): the ops/customer-
            # service recipients work in Asia/Shanghai, which has no DST, so
            # a fixed offset is exact — and avoids the tzdata package
            # zoneinfo would need on Windows.
            occurred_at = (
                nlog.created_at.astimezone(_BEIJING_TZ).isoformat()
                if nlog.created_at else ""
            )

            if is_return_flow and order:
                # A return request/completion is a handoff to customer
                # service: they need the full context (return
                # type/reason/tracking, order items, original delivery
                # address), not a status-change notice — render the
                # detailed template (completed=True on RETURN_COMPLETED
                # switches the intro/subject, layout stays identical).
                subject, text_content, html_content = render_return_request_email(
                    source_order_id=nlog.source_order_id or "",
                    store_order_id=order.store_order_id or "",
                    store_name=(client.name if client else "") or (store_id or ""),
                    order_items=(order.order_data or {}).get("items") or [],
                    return_request=_latest_return_request(order),
                    delivery_address=_delivery_address_dict(session, order),
                    order_status=nlog.to_status,
                    occurred_at=occurred_at,
                    view_url=view_url,
                    subject_prefix="[RETURN] ",
                    completed=nlog.to_status == OrderStatus.RETURN_COMPLETED.value,
                )
            else:
                # A rework order's shipped notification carries the
                # logistics details: the [REWORK] email reads the order's
                # persisted OrderShipment rows (written by the
                # package_shipped webhook handler before this dispatch).
                shipments = None
                if (
                    nlog.category == RETURN_REWORK_CATEGORY
                    and nlog.to_status == OrderStatus.SHIPPED.value
                    and nlog.order_id
                ):
                    shipments = []
                    for row in session.exec(
                        select(OrderShipment)
                        .where(OrderShipment.order_id == nlog.order_id)
                        .order_by(OrderShipment.id)
                    ).all():
                        ship_dt = row.ship_date
                        if ship_dt is not None and ship_dt.tzinfo is None:
                            # The DateTime column reads back timezone-naive
                            # UTC (SQLite and Postgres alike) — pin it to UTC
                            # instead of letting astimezone() read it as
                            # server-local.
                            ship_dt = ship_dt.replace(tzinfo=timezone.utc)
                        shipments.append({
                            "carrier": row.carrier or "",
                            "tracking_number": row.tracking_number or "",
                            "tracking_url": row.tracking_url or "",
                            "ship_date": (
                                ship_dt.astimezone(_BEIJING_TZ).strftime("%Y-%m-%d %H:%M")
                                if ship_dt else ""
                            ),
                            "items": row.items or [],
                        })
                    if shipments:
                        logger.info(
                            "[Celery] Rework shipped email for log %s includes "
                            "%s shipment(s) of order %s",
                            log_id, len(shipments), nlog.order_id,
                        )
                subject, text_content, html_content = render_order_status_email(
                    order_id=nlog.order_id or "",
                    from_status=nlog.from_status or "",
                    to_status=nlog.to_status,
                    level=nlog.level,
                    message=nlog.message or "",
                    source_order_id=nlog.source_order_id or "",
                    store_name=(client.name if client else "") or (store_id or ""),
                    occurred_at=occurred_at,
                    subject_prefix=subject_prefix,
                    view_url=view_url,
                    cooling_off_seconds=(
                        order.cooling_off_seconds
                        if order and nlog.to_status == OrderStatus.COOLING_OFF.value
                        else None
                    ),
                    shipments=shipments,
                    reminder=(
                        _PARALLEL_CARD_CANCEL_REMINDER
                        if is_cancel_category_row
                        and order
                        and order.type == OrderType.PARALLEL_CARD
                        else (
                            _PARALLEL_CARD_REFUND_REMINDER
                            if is_parallel_card_refund_alert
                            and order
                            and order.type == OrderType.PARALLEL_CARD
                            else ""
                        )
                    ),
                    action_label=refund_action_label,
                    action_url=refund_action_url,
                    subject_override=refund_subject_override,
                    # the alert row's from/to values are alert metadata, not
                    # a transition of the parallel card itself — hide the
                    # Status Change row on refund alert emails
                    show_status_change=not bool(refund_subject_override),
                )

            failed = [
                r for r in recipients
                if not email_service.send_email(r, subject, html_content, text_content)
            ]
            if not failed:
                nlog.process_status = WebhookProcessStatus.PROCESSED
                nlog.details = json.dumps({"sent_to": recipients})
                nlog.updated_at = datetime.now(timezone.utc)
                session.add(nlog)
                session.commit()
                logger.info("[Celery] Status email sent for log %s to %s", log_id, recipients)
                return True

            return _retry_or_fail_email(
                session, nlog, f"SendGrid send failed for: {', '.join(failed)}",
            )

    except Exception as e:
        logger.error(
            "[Celery] notify_order_status_email failed for log %s: %s",
            log_id, e, exc_info=True,
        )
        try:
            with Session(engine) as session:
                nlog = session.exec(
                    select(NotificationEmailLog).where(NotificationEmailLog.id == log_id)
                ).first()
                if not nlog:
                    return True
                return _retry_or_fail_email(session, nlog, str(e))
        except Exception as log_err:
            logger.error("[Celery] Failed to update notification email log: %s", log_err)
            return False
