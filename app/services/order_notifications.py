"""Level-based order status change recording and email notification dispatch.

Every order status transition goes through ``record_status_change()``: it
sets the new status and appends a level-tagged entry to ``order.logs``
(NotificationLevel: info/warning/error) via the single write path
``OrderService.append_log``. ``enqueue_status_change_email()`` then persists
a pending ``NotificationEmailLog`` and dispatches the ``notify_order_status_email``
Celery task, which resolves the client's per-level recipients
(``clients.notification_config``) and sends the email via SendGrid —
unconfigured levels simply mark the log ``skipped``, so clients without
a config keep today's behaviour exactly.
"""
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlmodel import Session

from app.models.notification import (
    EMAIL_MUTED_STATUSES,
    NotificationEmailLog,
    NotificationLevel,
    RETURN_REWORK_CATEGORY,
    STATUS_NOTIFICATION_LEVEL,
    return_rework_notification_category,
    status_notification_level,
)
from app.models.order import Order, OrderStatus
from app.models.webhook_log import WebhookProcessStatus

logger = logging.getLogger(__name__)


def record_status_change(
    order: Order,
    new_status: OrderStatus,
    action: str,
    message: str,
    worker: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Tuple[OrderStatus, NotificationLevel]:
    """
    Set ``order.status``, refresh ``order.updated_at`` and append a
    level-tagged entry to ``order.logs``.

    Returns ``(previous_status, notification_level)``. Does NOT commit —
    callers keep their existing add/commit flow; once committed they should
    call ``enqueue_status_change_email()`` so the change is also dispatched
    as a per-level email notification.

    ``extra`` merges additional fields into the log entry (e.g. the webhook
    handler's ``event_status``); ``worker`` names the writer like the plain
    ``OrderService.append_log`` entries do.
    """
    # Lazy import: services.order imports this module at the top, so pulling
    # order_service here keeps the import graph acyclic (same pattern as the
    # notify_oms/notify_vfs lazy imports in tasks/orders.py).
    from app.services.order import order_service

    from_status = order.status
    order.status = new_status
    # A status transition is a real update: refresh updated_at alongside it
    # (the column has no onupdate hook, so a plain UPDATE would otherwise
    # leave it at the row's last explicit write).
    order.updated_at = datetime.now(timezone.utc)
    level = status_notification_level(new_status)
    order_service.append_log(
        order, action, message, level=level.value, worker=worker, extra=extra
    )
    return from_status, level


def enqueue_status_change_email(
    session: Session,
    order: Order,
    from_status: Optional[OrderStatus],
    to_status: OrderStatus,
    level: NotificationLevel,
    message: str,
) -> Optional[int]:
    """
    Persist a pending ``NotificationEmailLog`` for the transition and
    dispatch the ``notify_order_status_email`` task.

    ``from_status`` is ``None`` for a newly created order's first transition
    (rendered as "new" in the email); ``to_status`` is always concrete.

    Transitions into ``EMAIL_MUTED_STATUSES`` (PENDING / PROCESSING) return
    ``None`` before any DB write — order.logs keeps the entry, but no email
    is dispatched. COOLING_OFF is deliberately NOT muted: entering the
    cooling-off period is a notifyable event (its duration rides on
    ``order.cooling_off_seconds`` and is rendered in the email body).

    When the transition belongs to the ``return_rework`` notification type
    (return request/completion, or any status change of a rework order —
    see ``return_rework_notification_category``), a SECOND log row tagged
    with the category is created and dispatched: its recipients come from
    the client's ``notification_config.return_rework`` list, independent of
    the level-based row above (which still fires as before).

    Call only AFTER the status change has been committed — the task re-reads
    the order and the client's ``notification_config`` from the DB, so no
    lookups happen here and unconfigured clients cost just one INSERT plus
    one task that immediately marks itself ``skipped``. Returns the level
    log id.
    """
    if to_status in EMAIL_MUTED_STATUSES:
        logger.info(
            "[notify] Email dispatch muted for %s transition of order %s",
            to_status.value, order.order_id,
        )
        return None

    # Lazy import: tasks.notifications pulls in the task graph (and would
    # circularly import services through app.tasks.orders) — same pattern as
    # the notify_oms/notify_vfs lazy imports in tasks/orders.py.
    from app.tasks.notifications import notify_order_status_email

    log = NotificationEmailLog(
        order_id=order.order_id,
        source_order_id=order.source_order_id,
        store_id=order.store_id,
        from_status=from_status.value if from_status else None,
        to_status=to_status.value,
        level=level.value,
        message=(message or "")[:1000] or None,
        process_status=WebhookProcessStatus.RECEIVED,
    )
    session.add(log)
    session.commit()
    session.refresh(log)
    notify_order_status_email.delay(log_id=log.id)

    category = return_rework_notification_category(order, to_status)
    if category == RETURN_REWORK_CATEGORY:
        enqueue_return_rework_category_email(
            session, order, from_status, to_status, level, message,
        )

    return log.id


def enqueue_return_rework_category_email(
    session: Session,
    order: Order,
    from_status: Optional[OrderStatus],
    to_status: OrderStatus,
    level: NotificationLevel,
    message: str,
) -> Optional[int]:
    """
    Persist and dispatch a ``return_rework``-category email row only.

    The same row ``enqueue_status_change_email`` creates for transitions
    belonging to the return/rework notification type (see
    ``return_rework_notification_category``), extracted so callers outside
    the level-based flow can notify that group directly — e.g. a parallel
    card cancelled because its base card received a return request (a
    CANCELLED transition that does not belong to the category by
    ``(order, to_status)`` alone). No level-based row is created and no
    VFS/OMS postback is triggered.

    Call only AFTER the status change has been committed. Returns the
    category log id, or ``None`` when the transition is muted.
    """
    if to_status in EMAIL_MUTED_STATUSES:
        return None

    # Lazy import: tasks.notifications pulls in the task graph (and would
    # circularly import services through app.tasks.orders) — same pattern
    # as enqueue_status_change_email above.
    from app.tasks.notifications import notify_order_status_email

    category_log = NotificationEmailLog(
        order_id=order.order_id,
        source_order_id=order.source_order_id,
        store_id=order.store_id,
        from_status=from_status.value if from_status else None,
        to_status=to_status.value,
        level=level.value,
        category=RETURN_REWORK_CATEGORY,
        message=(message or "")[:1000] or None,
        process_status=WebhookProcessStatus.RECEIVED,
    )
    session.add(category_log)
    session.commit()
    session.refresh(category_log)
    notify_order_status_email.delay(log_id=category_log.id)
    logger.info(
        "[notify] %s email dispatched for %s transition of order %s (log %s)",
        RETURN_REWORK_CATEGORY, to_status.value, order.order_id, category_log.id,
    )
    return category_log.id


def enqueue_parallel_card_refund_email(
    session: Session,
    parallel_card: Order,
    base_order: Order,
) -> Optional[int]:
    """
    Persist and dispatch the "parallel card of a refunded base card" alert
    email to the ``return_rework`` group.

    The row rides the SAME mechanism as the other category rows
    (``NotificationEmailLog`` with category ``return_rework`` +
    ``notify_order_status_email``), but carries the alert's own semantics:
    ``order_id`` / ``source_order_id`` point at the PARALLEL CARD (so the
    email's action button links to the parallel card's order page), while
    ``to_status='refunded'`` marks the row as a refund alert — the
    ``notify_order_status_email`` task renders the Topps-Now-confirmation
    reminder and the red "Cancel Shipment" button for exactly this shape.
    ``from_status`` records the parallel card's status when the alert fired.

    No order status changes, no VFS/OMS postback: the decision whether to
    stop the shipment is made by a human (Topps Now customer service), not
    by the gateway. Call after the triggering write (the base card's refund
    transition, or the parallel card's creation) has been committed. Returns
    the category log id, or ``None`` when the alert is muted.
    """
    to_status = OrderStatus.REFUNDED
    if to_status in EMAIL_MUTED_STATUSES:
        return None

    # Lazy import: tasks.notifications pulls in the task graph (and would
    # circularly import services through app.tasks.orders) — same pattern as
    # enqueue_status_change_email above.
    from app.tasks.notifications import notify_order_status_email

    message = (
        f"Base card order {base_order.source_order_id} has been refunded. "
        f"This parallel card order was received for a refunded base card — "
        f"please contact Topps Now customer service to confirm whether the "
        f"shipment should be stopped."
    )
    category_log = NotificationEmailLog(
        order_id=parallel_card.order_id,
        source_order_id=parallel_card.source_order_id,
        store_id=parallel_card.store_id,
        from_status=parallel_card.status.value,
        to_status=to_status.value,
        level=status_notification_level(to_status).value,
        category=RETURN_REWORK_CATEGORY,
        message=message[:1000],
        process_status=WebhookProcessStatus.RECEIVED,
    )
    session.add(category_log)
    session.commit()
    session.refresh(category_log)
    notify_order_status_email.delay(log_id=category_log.id)
    logger.info(
        "[notify] Parallel-card refund alert email dispatched for parallel "
        "card %s (base card %s, log %s)",
        parallel_card.order_id, base_order.source_order_id, category_log.id,
    )
    return category_log.id


def resolve_notification_recipients(
    notification_config: Optional[Dict[str, Any]],
    level,
) -> List[str]:
    """
    Email addresses subscribed to a routing key per a client's config dict
    (``{"info"|"warning"|"error"|"return_rework": {"enabled": bool,
    "emails": [...]}}``).

    *level* is the routing key: a ``NotificationLevel`` member (level-based
    rows) or a plain string such as ``"return_rework"`` (type-based rows).

    Empty list when the config is missing, the key is disabled, or it has
    no addresses — the caller treats that as "nothing to send".
    """
    if isinstance(level, NotificationLevel):
        key = level.value
    else:
        key = str(level)
    if not notification_config:
        return []
    setting = notification_config.get(key) or {}
    if not setting.get("enabled"):
        return []
    return list(setting.get("emails") or [])


def level_tag(level: NotificationLevel) -> str:
    """Uppercase level token for email subjects (info -> INFO)."""
    return level.value.upper()
