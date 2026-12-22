from sqlmodel import SQLModel, Field, Relationship, Column
from sqlalchemy import JSON, Text, Enum as SAEnum
from typing import Optional, List, Dict, Any
from datetime import datetime,timezone
from enum import Enum
from app.models.base import BaseModel


class OrderStatus(str, Enum):
    """Order status enumeration."""
    RECEIVED = "received"
    PENDING = "pending"
    VALIDATED = "validated"
    COOLING_OFF = "coolingoff"
    PROCESSING = "processing"
    PRINTREADY = "printready"
    PRINTED = "printed"
    PRODUCED = "produced"
    CANCELLED = "cancelled"
    FAILED = "failed"
    ERRORED = "errored"
    SHIPPED = "shipped"
    RETURNING = "returning"
    RETURN_COMPLETED = "returncompleted"
    REFUNDED = "refunded"


class OrderType(str, Enum):
    """Order type enumeration."""
    BASE_CARD = "base_card"
    PARALLEL_CARD = "parallel_card"
    REWORK = "rework"


# Order state machine - defines valid status transitions
ORDER_STATE_TRANSITIONS: Dict[OrderStatus, List[OrderStatus]] = {
    # 初始狀態：訂單剛接收
    OrderStatus.RECEIVED: [
        OrderStatus.PENDING,      # 進入待處理隊列
        OrderStatus.CANCELLED,    # 可直接取消
        OrderStatus.FAILED,       # 接收失敗
        OrderStatus.ERRORED       # 接收過程出錯
    ],
    # 待處理：進行驗證
    OrderStatus.PENDING: [
        OrderStatus.VALIDATED,    # 驗證通過
        OrderStatus.CANCELLED,    # 取消訂單
        OrderStatus.FAILED,       # 驗證失敗
        OrderStatus.ERRORED       # 驗證過程異常
    ],
    # 驗證通過：進入處理階段
    OrderStatus.VALIDATED: [
        OrderStatus.COOLING_OFF,  # client 有配置冷靜期時先進入冷靜期
        OrderStatus.PROCESSING,   # 無冷靜期直接進入處理中
        OrderStatus.CANCELLED,    # 取消訂單
        OrderStatus.FAILED,       # 準備處理失敗
        OrderStatus.ERRORED       # 準備過程異常
    ],
    # 冷靜期：按 client 配置的秒數等待後才推送 QPMN（與 PENDING/PROCESSING
    # 一樣為內部狀態，不會通知 OMS/VFS）
    OrderStatus.COOLING_OFF: [
        OrderStatus.PROCESSING,   # 冷靜期結束，進入處理中
        OrderStatus.CANCELLED,    # 冷靜期內可取消訂單
        OrderStatus.FAILED,       # 推送準備失敗
        OrderStatus.ERRORED       # 冷靜期過程異常
    ],
    # 處理中：正在處理訂單（如檔案準備、排版等）
    OrderStatus.PROCESSING: [
        OrderStatus.PRINTREADY,   # 處理完成，進入列印隊列
        OrderStatus.CANCELLED,    # 取消訂單
        OrderStatus.FAILED,       # 處理失敗
        OrderStatus.ERRORED       # 處理過程異常
    ],
    # 列印就緒：已經 Push 到 QPMN，不能經「訂單取消」API 取消，但可經「發貨取消」
    # API（QPMN §3.4）取消，直到 SHIPPED 為止
    OrderStatus.PRINTREADY: [
        OrderStatus.PRINTED,      # 列印完成
        OrderStatus.CANCELLED,    # 經 QPMN 發貨取消 API 取消
        OrderStatus.FAILED,       # 列印失敗
        OrderStatus.ERRORED       # 列印過程異常
    ],
    # 已列印（單一組件完成）：等待其餘組件一併列印完成，可經「發貨取消」API 取消
    OrderStatus.PRINTED: [
        OrderStatus.PRODUCED,     # 全部訂單項目已完成生產
        OrderStatus.CANCELLED,    # 經 QPMN 發貨取消 API 取消
        OrderStatus.FAILED,       # 生產過程失敗
        OrderStatus.ERRORED       # 生產過程異常
    ],
    # 已完成生產：全部訂單項目均已列印完成，準備出貨，可經「發貨取消」API 取消
    OrderStatus.PRODUCED: [
        OrderStatus.SHIPPED,      # 已出貨（終端狀態）
        OrderStatus.CANCELLED,    # 經 QPMN 發貨取消 API 取消
        OrderStatus.FAILED,       # 出貨準備失敗
        OrderStatus.ERRORED       # 出貨過程異常
    ],
    # 失敗狀態：可重試
    OrderStatus.FAILED: [
        OrderStatus.PENDING,      # 重新回到待處理
        OrderStatus.RECEIVED,     # 重新從頭開始
        OrderStatus.CANCELLED,    # 放棄重試
    ],
    # 錯誤狀態：需人工介入後重試或取消
    OrderStatus.ERRORED: [
        OrderStatus.PENDING,      # 人工修復後重試
        OrderStatus.CANCELLED,    # 人工決定取消
    ],
    # 已出貨：可發起退貨（OMS 退貨 API）或退款（platform refund API）
    OrderStatus.SHIPPED: [
        OrderStatus.RETURNING,    # 已出貨訂單退貨中
        OrderStatus.REFUNDED,     # 已出貨訂單退款
    ],
    # 退貨中：等待退貨完成（完成信號待 QPMN 定義反饋事件後接入）
    OrderStatus.RETURNING: [
        OrderStatus.RETURN_COMPLETED,  # 退貨完成
        OrderStatus.REFUNDED,     # 退貨中訂單退款
    ],
    # 終端狀態：不可再轉移
    OrderStatus.CANCELLED: [],    # 已取消（終端）
    OrderStatus.RETURN_COMPLETED: [  # 退貨完成後仍可退款（platform refund API）
        OrderStatus.REFUNDED,
    ],
    # 已退款（終端）：platform refund API 套用後的狀態
    OrderStatus.REFUNDED: [],    # 已退款（終端）
}


def can_transition(from_status: OrderStatus, to_status: OrderStatus) -> bool:
    """
    Check if a status transition is valid.

    Args:
        from_status: Current order status
        to_status: Target status to transition to

    Returns:
        True if the transition is allowed, False otherwise.
    """
    allowed = ORDER_STATE_TRANSITIONS.get(from_status, [])
    return to_status in allowed


# Internal status -> external event status code (QPMN's real Site Flow status
# vocabulary, not the earlier placeholder strings). Statuses not listed here
# (PENDING, VALIDATED, COOLING_OFF, PROCESSING, FAILED) are internal only and
# never notified — QPMN confirmed it does not send a DataReady event.
# Note: SHIPPED's "package_shipped" is reported by QPMN via a separate
# shipment feedback event (发货单反馈), not the same order-status feed as the
# other rows here — confirm how that arrives before wiring it up.
STATUS_EVENT_MAP: Dict[OrderStatus, str] = {
    OrderStatus.RECEIVED: "order_item_received",
    OrderStatus.PRINTREADY: "order_item_audited",
    OrderStatus.PRINTED: "order_item_produced",
    OrderStatus.SHIPPED: "package_shipped",
    OrderStatus.CANCELLED: "order_item_canceled",
    OrderStatus.ERRORED: "order_item_failed",
    OrderStatus.RETURN_COMPLETED: "order_return_completed",
}

# Reverse lookup: external event status code -> internal status
EVENT_STATUS_MAP: Dict[str, OrderStatus] = {v: k for k, v in STATUS_EVENT_MAP.items()}

# Linear order of the statuses an order_item_* event can drive the order
# through. QPMN sends one event per item, so a multi-item order can receive
# events for several items interleaved — only the most-advanced item's
# status should ever land on the order.
ITEM_EVENT_STATUS_ORDER: List[OrderStatus] = [
    OrderStatus.RECEIVED,
    OrderStatus.PRINTREADY,
    OrderStatus.PRINTED,
]


def is_item_event_superseded(order_status: OrderStatus, new_status: OrderStatus) -> bool:
    """True if an order_item_* event's ``new_status`` is at or behind where
    the order already is — i.e. a different item already pushed the order
    further, and this event should be acknowledged but not applied.

    Only considers the forward order_item_* path (``ITEM_EVENT_STATUS_ORDER``);
    ``order_item_canceled``/``order_item_failed`` targets always fall through
    to the normal invalid-transition handling since those are worth surfacing
    even if another item has moved ahead.
    """
    if order_status in (
        OrderStatus.PRODUCED,
        OrderStatus.CANCELLED,
        OrderStatus.SHIPPED,
        OrderStatus.RETURNING,
        OrderStatus.RETURN_COMPLETED,
        OrderStatus.ERRORED,
    ):
        # PRODUCED means every item already reported produced (TI-65) — any
        # order_item_* event arriving after that is a straggler, same as the
        # other terminal/near-terminal statuses below (RETURNING and
        # RETURN_COMPLETED included: a returned order has long shipped).
        return new_status in ITEM_EVENT_STATUS_ORDER
    if order_status == OrderStatus.PROCESSING and new_status == OrderStatus.RECEIVED:
        # QPMN's order_item_received webhook always arrives after push_order()
        # has already moved the order past RECEIVED (PENDING/VALIDATED/
        # PROCESSING all happen synchronously, before QPMN even echoes the
        # receipt back) — treat it as a stale, safe-to-ignore confirmation
        # rather than an invalid transition.
        return True
    if order_status in ITEM_EVENT_STATUS_ORDER and new_status in ITEM_EVENT_STATUS_ORDER:
        return ITEM_EVENT_STATUS_ORDER.index(new_status) <= ITEM_EVENT_STATUS_ORDER.index(order_status)
    return False

# Internal status -> OMS API-002 status code. Distinct from STATUS_EVENT_MAP
# (QPMN's own vocabulary) -- QPMN and OMS use different wire vocabularies
# even though "dataready" happens to overlap.
OMS_STATUS_MAP: Dict[OrderStatus, str] = {
    OrderStatus.RECEIVED: "received",
    OrderStatus.VALIDATED: "dataready",
    OrderStatus.PRINTREADY: "printready",
    OrderStatus.PRINTED: "printed",
    OrderStatus.PRODUCED: "produced",
    OrderStatus.SHIPPED: "shipped",
    OrderStatus.CANCELLED: "cancelled",
    OrderStatus.ERRORED: "error",
    OrderStatus.RETURNING: "returning",
    OrderStatus.RETURN_COMPLETED: "returncompleted",
}


class Destination(SQLModel):
    """Destination model for order routing."""
    name: str = Field(..., description="Account name for order destination")


class Address(SQLModel):
    """Shipping address model."""
    name: Optional[str] = Field(None, description="Recipient name")
    companyName: Optional[str] = Field(None, description="Company name")
    address1: Optional[str] = Field(None, description="Street address")
    town: Optional[str] = Field(None, description="City/Town")
    state: Optional[str] = Field(None, description="State/Province")
    postcode: Optional[str] = Field(None, description="Postal code")
    isoCountry: Optional[str] = Field(None, description="ISO country code (e.g., US)")
    email: Optional[str] = Field(None, description="Contact email")
    phone: Optional[str] = Field(None, description="Contact phone")


class Carrier(SQLModel):
    """Shipping carrier model."""
    code: Optional[str] = Field(None, description="Carrier code (e.g., fedex)")
    service: Optional[str] = Field(None, description="Service level (e.g., ground)")
    serviceId: Optional[str] = Field(None, description="Service identifier")


class Shipment(SQLModel):
    """Shipment model."""
    shipTo: Optional[Address] = Field(None, description="Shipping address")
    carrier: Optional[Carrier] = Field(None, description="Carrier information")


class Color(SQLModel):
    """Color specification for print components."""
    side1: Optional[str] = Field(None, description="Front side color")
    side2: Optional[str] = Field(None, description="Back side color")


class Finish(SQLModel):
    """Finish specification for print components."""
    side1: Optional[str] = Field(None, description="Front side finish")
    side2: Optional[str] = Field(None, description="Back side finish")


class Component(SQLModel):
    """Component model for order items."""
    code: Optional[str] = Field(None, description="Component code")
    fetch: Optional[bool] = Field(True, description="Whether to fetch from URL")
    path: Optional[str] = Field(None, description="File path or URL")
    width: Optional[int] = Field(None, description="Width in pixels/dots")
    height: Optional[int] = Field(None, description="Height in pixels/dots")
    pages: Optional[int] = Field(None, description="Number of pages")
    paperId: Optional[str] = Field(None, description="Paper type identifier")
    attributes: Optional[Dict[str, Any]] = Field(None, sa_column=Column(JSON), description="Custom attributes")
    colour: Optional[Color] = Field(None, description="Color specification")
    finish: Optional[Finish] = Field(None, description="Finish specification")


class OrderItem(SQLModel):
    """Order item model."""
    sku: str = Field(..., description="Product SKU")
    sourceItemId: Optional[str] = Field(None, description="External item ID")
    quantity: Optional[int] = Field(1, ge=1, description="Order quantity")
    printQuantity: Optional[int] = Field(None, ge=1, description="Print quantity")
    unitPrice: Optional[float] = Field(None, ge=0, description="Unit price")
    unitCost: Optional[float] = Field(None, ge=0, description="Unit cost")
    unitWeight: Optional[float] = Field(None, ge=0, description="Unit weight")
    productDescription: Optional[str] = Field(None, description="Product description")
    totalPages: Optional[int] = Field(None, ge=0, description="Total pages")
    components: Optional[List[Component]] = Field(None, sa_column=Column(JSON), description="Item components")


class OrderData(SQLModel):
    """Order data model containing order details."""
    sourceOrderId: str = Field(..., description="External order ID from source system")
    postbackAddress: Optional[str] = Field(None, description="Webhook callback URL")
    items: List[OrderItem] = Field(..., min_length=1, sa_column=Column(JSON), description="Order line items")
    shipments: Optional[List[Shipment]] = Field(None, sa_column=Column(JSON), description="Shipping information")


class Order(BaseModel, table=True):
    """Order model representing print orders in the system."""

    __tablename__ = "orders"

    order_id: str = Field(unique=True, index=True, nullable=False, description="Internal order ID (_id)")
    source_account: str = Field(nullable=False, index=True, description="Source account name")
    source_order_id: str = Field(nullable=False, index=True, description="External order ID from source")
    destination: Optional[Dict[str, Any]] = Field(None, sa_column=Column(JSON), description="Destination information")
    source: Optional[Dict[str, Any]] = Field(None, sa_column=Column(JSON), description="Source information")
    order_data: Optional[Dict[str, Any]] = Field(None, sa_column=Column(JSON), description="Complete order data")
    status: OrderStatus = Field(
        default=OrderStatus.PENDING,
        description="Current order status",
        sa_column=Column(
            SAEnum(OrderStatus, values_callable=lambda x: [e.value for e in x], name="orderstatus"),
            nullable=False,
        ),
    )
    logs: Optional[List[Dict[str, Any]]] = Field(None, sa_column=Column(JSON), description="Order processing logs")
    files: Optional[List[Dict[str, Any]]] = Field(None, sa_column=Column(JSON), description="Associated files")
    version: int = Field(default=1, description="Document version (__v)")
    store_id: Optional[str] = Field(None, index=True, description="Store identifier")
    store_order_id: Optional[str] = Field(None, max_length=255, index=True, description="Store order ID for external reference")
    partner_order_id: Optional[str] = Field(
        None, max_length=255,
        description="QPMN partner order number (data.logisticsInfo.orderNumber from the store order detail), captured by the platform order-query endpoint",
    )
    store_order_item_ids: Optional[List[str]] = Field(
        None, sa_column=Column(JSON),
        description="QPMN-assigned ids of every order item pushed for this order (captured from the create-order response), used to detect when all items have been produced",
    )
    produced_item_ids: Optional[List[str]] = Field(
        None, sa_column=Column(JSON),
        description="QPMN order item ids that have reported order_item_produced so far",
    )
    type: OrderType = Field(
        default=OrderType.BASE_CARD,
        description="Order type: base card, parallel card, or rework",
        sa_column=Column(
            SAEnum(OrderType, values_callable=lambda x: [e.value for e in x], name="ordertype"),
            nullable=False,
            server_default="base_card",
        ),
    )
    barcode: Optional[str] = Field(None, max_length=32, description="Barcode for the order")
    cooling_off_seconds: Optional[int] = Field(
        None,
        description=(
            "Cooling-off period (seconds) actually applied to this order when it "
            "entered COOLING_OFF (snapshot of the client's config; NULL = never "
            "cooled off). Exposed to the platform frontend for countdown display"
        ),
    )
    creation_payload: Optional[Dict[str, Any]] = Field(
        None,
        sa_column=Column(JSON),
        description="QPMN create-order payload submitted by the last push attempt",
    )
    refund: Optional[Dict[str, Any]] = Field(
        None,
        sa_column=Column(JSON),
        description="Refund information (JSON) recorded when the platform refund API is applied; non-NULL means the order has been refunded",
    )
