from sqlmodel import SQLModel, Field, Column
from sqlalchemy import JSON, Text
from typing import Optional, List, Dict, Any
from enum import Enum
from app.models.base import BaseModel
from app.models.order import Order, OrderStatus, OrderType
from app.models.webhook_log import WebhookProcessStatus


class NotificationLevel(str, Enum):
    """Severity level of an order status change event.

    Levels tag every status transition written to ``order.logs`` and gate
    per-client email notifications (``clients.notification_config``).
    """

    INFO = "info"          # Normal status flow (received → ... → shipped)
    WARNING = "warning"    # Needs attention (order cancelled)
    ERROR = "error"        # Failed / errored, likely needs human intervention


# OrderStatus -> notification level. Every OrderStatus must appear here —
# status_notification_level() falls back to INFO for unmapped (future)
# statuses, but tests assert full coverage so a new status forces a
# conscious level decision.
STATUS_NOTIFICATION_LEVEL: Dict[OrderStatus, NotificationLevel] = {
    OrderStatus.RECEIVED: NotificationLevel.INFO,
    OrderStatus.PENDING: NotificationLevel.INFO,
    OrderStatus.VALIDATED: NotificationLevel.INFO,
    OrderStatus.COOLING_OFF: NotificationLevel.INFO,
    OrderStatus.PROCESSING: NotificationLevel.INFO,
    OrderStatus.PRINTREADY: NotificationLevel.INFO,
    OrderStatus.PRINTED: NotificationLevel.INFO,
    OrderStatus.PRODUCED: NotificationLevel.INFO,
    OrderStatus.SHIPPED: NotificationLevel.INFO,
    OrderStatus.CANCELLED: NotificationLevel.WARNING,
    OrderStatus.FAILED: NotificationLevel.ERROR,
    OrderStatus.ERRORED: NotificationLevel.ERROR,
    # 退貨中需要關注（退貨完成為正常終態，info 即可）
    OrderStatus.RETURNING: NotificationLevel.WARNING,
    OrderStatus.RETURN_COMPLETED: NotificationLevel.INFO,
    # 退款是售後事件，母單不再出貨 / 平行卡需人工確認是否停止發貨
    OrderStatus.REFUNDED: NotificationLevel.WARNING,
}


def status_notification_level(status: OrderStatus) -> NotificationLevel:
    """Level for a status; INFO for anything unmapped (e.g. future statuses)."""
    return STATUS_NOTIFICATION_LEVEL.get(status, NotificationLevel.INFO)


# Statuses that never dispatch an email notification, regardless of the
# client's notification_config: PENDING and PROCESSING are high-frequency
# intermediate states. order.logs still records those transitions (with
# their level) — only the email dispatch is suppressed, in
# enqueue_status_change_email().
EMAIL_MUTED_STATUSES = frozenset({
    OrderStatus.PENDING,
    OrderStatus.PROCESSING,
})

# Routing key of the "return_rework" notification type: an opt-in channel
# whose subscribers receive ONLY after-sales events — return requests
# (RETURNING), return completions (RETURN_COMPLETED) and every status
# change of rework orders. Configured per client under
# clients.notification_config.return_rework, independent of the
# info/warning/error level routing; the level emails for the same
# transition keep firing as before.
RETURN_REWORK_CATEGORY = "return_rework"


def return_rework_notification_category(
    order: Order, to_status: OrderStatus
) -> Optional[str]:
    """Return RETURN_REWORK_CATEGORY when the transition belongs to the
    return/rework notification type, else None.

    * any status change of an order whose type is REWORK;
    * any order entering RETURNING (return request accepted) or
      RETURN_COMPLETED.

    EMAIL_MUTED_STATUSES are enforced upstream in
    enqueue_status_change_email() and apply to this type as well.
    """
    if order.type == OrderType.REWORK:
        return RETURN_REWORK_CATEGORY
    if to_status in (OrderStatus.RETURNING, OrderStatus.RETURN_COMPLETED):
        return RETURN_REWORK_CATEGORY
    return None


class NotificationEmailLog(BaseModel, table=True):
    """One outbound status-change notification email attempt.

    A row is created (status ``received``) whenever an order changes status
    and the change is recorded via ``record_status_change``; the
    ``notify_order_status_email`` task then resolves the client's per-level
    recipients — marking the row ``skipped`` when that level is disabled or
    unconfigured — renders and sends the email, and marks it ``processed`` or
    retries with exponential backoff (``failed`` once exhausted). Mirrors the
    outbound WebhookLog pattern used for OMS/VFS postbacks.
    """

    __tablename__ = "notification_email_logs"

    order_id: Optional[str] = Field(None, index=True, max_length=64, description="Internal order ID of the transitioned order")
    source_order_id: Optional[str] = Field(None, max_length=64, description="External order ID (VFS sourceOrderId / OMS orderNo)")
    store_id: Optional[str] = Field(None, index=True, max_length=128, description="Store the order belongs to (recipients resolved per store)")
    from_status: Optional[str] = Field(None, max_length=32, description="Order status before the transition")
    to_status: str = Field(nullable=False, index=True, max_length=32, description="Order status after the transition")
    level: str = Field(nullable=False, index=True, max_length=16, description="NotificationLevel of the transition (info/warning/error)")
    category: Optional[str] = Field(None, index=True, max_length=32, description="Notification type routing key this row belongs to (e.g. 'return_rework'); NULL = the standard level-based email")
    message: Optional[str] = Field(None, sa_column=Column(Text), description="Log message attached to the transition, reused for the email body")
    recipients: Optional[List[str]] = Field(None, sa_column=Column(JSON), description="Resolved recipient addresses (filled by the task)")
    process_status: WebhookProcessStatus = Field(default=WebhookProcessStatus.RECEIVED, nullable=False, index=True, description="Processing result")
    details: Optional[str] = Field(None, sa_column=Column(Text), description="Skip reason / send summary / failure detail")
    retry_count: int = Field(default=0, nullable=False, description="Send retry count")
