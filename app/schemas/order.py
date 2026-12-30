from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Optional, List, Dict, Any, Union


class Destination(BaseModel):
    """Destination schema for order routing."""
    name: str = Field(..., description="Account name for order destination")


class Address(BaseModel):
    """Shipping address schema."""
    name: Optional[str] = Field(None, description="Recipient name")
    companyName: Optional[str] = Field(None, description="Company name")
    address1: Optional[str] = Field(None, description="Street address line 1")
    address2: Optional[str] = Field(None, description="Street address line 2")
    address3: Optional[str] = Field(None, description="Street address line 3")
    town: Optional[str] = Field(None, description="City/Town")
    state: Optional[str] = Field(None, description="State/Province")
    postcode: Optional[str] = Field(None, description="Postal code")
    isoCountry: Optional[str] = Field(None, description="ISO country code (e.g., US)")
    country: Optional[str] = Field(None, description="Country name (full text, e.g., 'Japan')")
    email: Optional[str] = Field(None, description="Contact email")
    phone: Optional[str] = Field(None, description="Contact phone")


class Carrier(BaseModel):
    """Shipping carrier schema."""
    code: Optional[str] = Field(None, description="Carrier code (e.g., fedex)")
    service: Optional[str] = Field(None, description="Service level (e.g., ground)")
    serviceId: Optional[str] = Field(None, description="Service identifier")
    alias: Optional[str] = Field(None, description="Carrier alias (e.g., 'tracked')")


class Shipment(BaseModel):
    """Shipment schema."""
    shipTo: Optional[Address] = Field(None, description="Shipping address")
    carrier: Optional[Carrier] = Field(None, description="Carrier information")
    shipmentIndex: Optional[int] = Field(None, description="Index linking items to this shipment")
    attachments: Optional[List[Any]] = Field(None, description="Shipment attachments")
    pspBranding: Optional[bool] = Field(None, description="PSP branding flag")
    returnAddress: Optional[Address] = Field(None, description="Return address")


class Color(BaseModel):
    """Color specification for print components."""
    side1: Optional[str] = Field(None, description="Front side color")
    side2: Optional[str] = Field(None, description="Back side color")


class Finish(BaseModel):
    """Finish specification for print components."""
    side1: Optional[str] = Field(None, description="Front side finish")
    side2: Optional[str] = Field(None, description="Back side finish")


class Component(BaseModel):
    """Component schema for order items."""
    code: Optional[str] = Field(None, description="Component code")
    fetch: Optional[bool] = Field(True, description="Whether to fetch from URL")
    path: Optional[str] = Field(None, description="File path or URL")
    localFile: Optional[bool] = Field(None, description="Whether the file is local")
    width: Optional[int] = Field(None, description="Width in pixels/dots")
    height: Optional[int] = Field(None, description="Height in pixels/dots")
    pages: Optional[int] = Field(None, description="Number of pages")
    paperId: Optional[str] = Field(None, description="Paper type identifier")
    attributes: Optional[Dict[str, Any]] = Field(None, description="Custom attributes")
    colour: Optional[Color] = Field(None, description="Color specification")
    finish: Optional[Finish] = Field(None, description="Finish specification")
    localFile: Optional[bool] = Field(None, description="Whether the file is local")
    extraData: Optional[List[Any]] = Field(None, description="Extra component data")


class OrderItem(BaseModel):
    """Order item schema."""
    sku: str = Field(..., description="Product SKU")
    sourceItemId: Optional[Union[str, int]] = Field(None, description="External item ID")
    quantity: Optional[int] = Field(1, ge=1, description="Order quantity")
    printQuantity: Optional[int] = Field(None, ge=1, description="Print quantity")
    unitPrice: Optional[float] = Field(None, ge=0, description="Unit price")
    unitCost: Optional[float] = Field(None, ge=0, description="Unit cost")
    unitWeight: Optional[float] = Field(None, ge=0, description="Unit weight")
    description: Optional[str] = Field(None, description="Item description")
    productDescription: Optional[str] = Field(None, description="Product description (alias for description)")
    pages: Optional[int] = Field(None, description="Number of pages")
    totalPages: Optional[int] = Field(None, ge=0, description="Total pages")
    shipmentIndex: Optional[int] = Field(None, description="Index linking this item to a shipment")
    components: Optional[List[Component]] = Field(None, description="Item components")
    extraData: Optional[Union[List[Any], Dict[str, Any]]] = Field(None, description="Extra item data (array of entries or a single object; productName is extracted from either shape)")


class StockItem(BaseModel):
    """Stock item schema for order data."""
    code: Optional[str] = Field(None, description="Stock item code")
    quantity: Optional[int] = Field(None, ge=0, description="Stock quantity")


class OrderData(BaseModel):
    """Order data schema containing order details."""
    sourceOrderId: str = Field(..., description="External order ID from source system")
    postbackAddress: Optional[str] = Field(None, description="Webhook callback URL")
    items: List[OrderItem] = Field(..., min_length=1, description="Order line items")
    shipments: Optional[List[Shipment]] = Field(None, description="Shipping information")
    stockItems: Optional[List[StockItem]] = Field(None, description="Stock items required for production")
    error: Optional[List[Any]] = Field(None, description="Error list, passthrough")
    extraData: Optional[List[Any]] = Field(None, description="Extra order data")
    printType: Optional[str] = Field(None, description="Print type (e.g., 'digital')")
    email: Optional[str] = Field(None, description="Customer email")
    amount: Optional[float] = Field(None, description="Order amount")
    customerName: Optional[str] = Field(None, description="Customer name")

    @model_validator(mode="after")
    def _source_item_ids_unique(self) -> "OrderData":
        """Siteflow contract: items[].sourceItemId is unique within the order.

        The value doubles as the order.files design-file key (see
        app.services.sku_matching.design_file_key), so duplicates would
        silently merge two items' uploaded files. Comparison mirrors that
        helper: str()-normalised (int 1 and "1" collide), None/blank values
        are treated as absent (they fall back to the composite key).
        """
        seen: set = set()
        for idx, item in enumerate(self.items):
            raw = item.sourceItemId
            if raw is None or not str(raw).strip():
                continue
            key = str(raw)
            if key in seen:
                raise ValueError(
                    f"orderData.items[{idx}].sourceItemId '{key}' is a duplicate — "
                    "sourceItemId must be unique within the order"
                )
            seen.add(key)
        return self


class OrderValidationRequest(BaseModel):
    """Schema for order validation request."""
    destination: Destination = Field(..., description="Order destination")
    orderData: OrderData = Field(..., description="Order data to validate")
    source: Optional[Dict[str, Any]] = Field(None, description="Source information")
    files: Optional[List[Any]] = Field(None, description="Associated files")


class OrderSubmissionRequest(BaseModel):
    """Schema for order submission request."""
    destination: Destination = Field(..., description="Order destination")
    orderData: OrderData = Field(..., description="Order data to submit")
    source: Optional[Dict[str, Any]] = Field(None, description="Source information")
    files: Optional[List[Any]] = Field(None, description="Associated files")


class FullOrder(BaseModel):
    """Complete order response schema."""
    id: str = Field(..., alias="_id", description="Internal order ID")
    destination: Optional[Dict[str, Any]] = Field(None, description="Destination information")
    source: Optional[Dict[str, Any]] = Field(None, description="Source information")
    orderData: Optional[Dict[str, Any]] = Field(None, description="Complete order data")
    version: int = Field(1, alias="__v", description="Document version")

    model_config = ConfigDict(populate_by_name=True)


class OrderValidationResponse(BaseModel):
    """Schema for order validation response.

    VFS requires ``orderData`` at the top level (at minimum ``sourceOrderId``
    nested inside it) — no ``success``/``order`` wrapper.
    """
    orderData: Dict[str, Any] = Field(..., description="Validated order data")


class OrderSubmissionResponse(BaseModel):
    """Schema for order submission response (SiteFlow-compatible)."""
    id: str = Field(..., alias="_id", description="Internal order ID")
    url: Optional[str] = Field(None, description="Pre-signed OSS URL to the uploaded order payload JSON")
    timestamp: str = Field(..., description="ISO-8601 timestamp of order creation")
    sourceAccountId: Optional[str] = Field(None, description="Base64-encoded store_id of the client")

    model_config = ConfigDict(populate_by_name=True)


class OrderSummary(BaseModel):
    """Order summary for list responses."""
    id: str = Field(..., alias="_id", description="Internal order ID")
    destination: Optional[Dict[str, Any]] = Field(None, description="Destination information")
    source: Optional[Dict[str, Any]] = Field(None, description="Source information")
    orderData: Optional[Dict[str, Any]] = Field(None, description="Order data summary")

    model_config = ConfigDict(populate_by_name=True)


class PlatformOrderSummary(BaseModel):
    """Platform order summary with additional fields."""
    id: str = Field(..., alias="_id", description="Internal order ID")
    sourceOrderId: str = Field(..., description="External order ID from source")
    destination: Optional[Dict[str, Any]] = Field(None, description="Destination information")
    source: Optional[Dict[str, Any]] = Field(None, description="Source information")
    orderData: Optional[Dict[str, Any]] = Field(None, description="Order data summary")
    status: str = Field(..., description="Current order status")
    logs: Optional[Any] = Field(None, description="Order processing logs")
    files: Optional[Any] = Field(None, description="Associated files")
    version: int = Field(0, description="Document version")
    storeId: Optional[str] = Field(None, description="Store identifier")
    storeOrderId: Optional[str] = Field(None, description="Store order ID")
    partnerOrderId: Optional[str] = Field(None, description="QPMN partner order number (data.logisticsInfo.orderNumber), captured by the platform order-query endpoint")
    type: str = Field("base_card", description="Order type (base_card, parallel_card or rework)")
    coolingOffSeconds: Optional[int] = Field(None, description="Cooling-off period (seconds) applied to this order; with the order_cooling_off log timestamp the frontend can render the countdown (NULL = no cooling-off)")
    creationPayload: Optional[Dict[str, Any]] = Field(None, description="QPMN create-order payload submitted by the last push attempt")
    refund: Optional[Dict[str, Any]] = Field(None, description="Refund information (JSON) recorded when the platform refund API was applied; NULL = the order has not been refunded")
    parentSourceOrderId: Optional[str] = Field(None, description="Parent order's sourceOrderId (parallel card: the base card; rework: the order this one redoes)")
    parentOrderId: Optional[str] = Field(None, description="Parent order's internal order ID (parallel card: the base card; rework: the order this one redoes)")
    parentStoreOrderId: Optional[str] = Field(None, description="Parent order's store order ID (parallel card: the base card; rework: the order this one redoes)")
    createdAt: Optional[str] = Field(None, description="Created timestamp")
    updatedAt: Optional[str] = Field(None, description="Updated timestamp")

    model_config = ConfigDict(populate_by_name=True)


class PlatformOrdersListResponse(BaseModel):
    """Schema for platform orders list response."""
    success: bool = Field(..., description="Request success status")
    count: int = Field(..., description="Total number of orders")
    page: int = Field(..., description="Current page number")
    pages: int = Field(..., description="Total number of pages")
    data: List[PlatformOrderSummary] = Field(..., description="List of order summaries")


class MaskedAddress(BaseModel):
    """Masked address schema for PII protection."""
    first_name: Optional[str] = Field(None, description="Masked first name")
    last_name: Optional[str] = Field(None, description="Masked last name")
    phone: Optional[str] = Field(None, description="Masked phone number")
    mobile: Optional[str] = Field(None, description="Masked mobile number")
    email: Optional[str] = Field(None, description="Masked email address")
    address1: Optional[str] = Field(None, description="Masked street address")
    address2: Optional[str] = Field(None, description="Masked street address line 2")
    postcode: Optional[str] = Field(None, description="Masked postal code")
    city: Optional[str] = Field(None, description="City (not masked)")
    state: Optional[str] = Field(None, description="State (not masked)")
    country: Optional[str] = Field(None, description="Country (not masked)")
    company: Optional[str] = Field(None, description="Masked company name")


class PlatformShipment(BaseModel):
    """Shipment tracking record from the ``order_shipments`` table.

    Populated by QPMN's ``package_shipped`` webhook; empty until the
    order ships."""
    id: Optional[int] = Field(None, description="Shipment record ID")
    qpmnShipmentId: Optional[str] = Field(None, description="QPMN's shipment id")
    shipmentIndex: Optional[int] = Field(None, description="Index linking this shipment to order_data.shipments / items")
    trackingNumber: Optional[str] = Field(None, description="Carrier tracking number")
    trackingUrl: Optional[str] = Field(None, description="Tracking URL")
    carrier: Optional[str] = Field(None, description="Shipping carrier")
    shipDate: Optional[str] = Field(None, description="Ship date (ISO 8601)")
    items: Optional[List[Dict[str, Any]]] = Field(None, description="Items in this shipment: [{itemId, quantity}]")


class ParallelCardShipment(BaseModel):
    """Shipment info derived from a parallel-card order's sourceOrderId.

    The shipping number is parsed from the ``_S`` suffix of the parallel
    card id (``{base}_{version}_S{shippingNo}``); the tracking URL points
    at 17TRACK with that number prefilled."""
    trackingNumber: str = Field(..., description="Shipping number parsed from the parallel-card order number")
    trackingUrl: str = Field(..., description="17TRACK tracking URL with the shipping number prefilled")


class PlatformFullOrder(BaseModel):
    """Complete platform order with all fields."""
    id: str = Field(..., alias="_id", description="Internal order ID")
    sourceOrderId: str = Field(..., description="External order ID from source")
    destination: Optional[Dict[str, Any]] = Field(None, description="Destination information")
    source: Optional[Dict[str, Any]] = Field(None, description="Source information")
    orderData: Optional[Dict[str, Any]] = Field(None, description="Complete order data")
    status: str = Field(..., description="Current order status")
    logs: Optional[Any] = Field(None, description="Order processing logs")
    files: Optional[Any] = Field(None, description="Associated files")
    version: int = Field(0, description="Document version")
    storeId: Optional[str] = Field(None, description="Store identifier")
    storeOrderId: Optional[str] = Field(None, description="Store order ID")
    partnerOrderId: Optional[str] = Field(None, description="QPMN partner order number (data.logisticsInfo.orderNumber), captured by the platform order-query endpoint")
    type: str = Field("base_card", description="Order type (base_card, parallel_card or rework)")
    coolingOffSeconds: Optional[int] = Field(None, description="Cooling-off period (seconds) applied to this order; with the order_cooling_off log timestamp the frontend can render the countdown (NULL = no cooling-off)")
    creationPayload: Optional[Dict[str, Any]] = Field(None, description="QPMN create-order payload submitted by the last push attempt")
    refund: Optional[Dict[str, Any]] = Field(None, description="Refund information (JSON) recorded when the platform refund API was applied; NULL = the order has not been refunded")
    parentSourceOrderId: Optional[str] = Field(None, description="Parent order's sourceOrderId (parallel card: the base card; rework: the order this one redoes)")
    parentOrderId: Optional[str] = Field(None, description="Parent order's internal order ID (parallel card: the base card; rework: the order this one redoes)")
    parentStoreOrderId: Optional[str] = Field(None, description="Parent order's store order ID (parallel card: the base card; rework: the order this one redoes)")
    parentRefund: Optional[Dict[str, Any]] = Field(None, description="Parallel-card orders only: the base card order's refund record, shown in the platform cancel-shipment confirmation dialog (NULL = base card not refunded)")
    createdAt: Optional[str] = Field(None, description="Created timestamp")
    updatedAt: Optional[str] = Field(None, description="Updated timestamp")
    deliveryAddress: Optional[MaskedAddress] = Field(None, description="Latest delivery address with PII masked")
    billingAddress: Optional[MaskedAddress] = Field(None, description="Latest billing address with PII masked")
    webhooks: Optional[List[Dict[str, Any]]] = Field(None, description="Webhook log records for this order, sorted by created_at ascending")
    shipments: Optional[List[PlatformShipment]] = Field(None, description="Shipment tracking records (order_shipments table, filled on package_shipped; empty until shipped)")
    parallelCardShipment: Optional[ParallelCardShipment] = Field(None, description="Parallel-card orders only: shipping number parsed from the order number + 17TRACK tracking URL")

    model_config = ConfigDict(populate_by_name=True)


class PlatformOrderDetailsResponse(BaseModel):
    """Schema for platform order details response."""
    success: bool = Field(True, description="Request success status")
    order: Optional[PlatformFullOrder] = Field(None, description="Complete order details")


class PlatformOrderRepublishResponse(BaseModel):
    """Schema for platform order republish response."""
    success: bool = Field(True, description="Request success status")
    message: str = Field(..., description="Republish result message")
    orderId: Optional[str] = Field(None, description="Internal order ID")
    status: Optional[str] = Field(None, description="Order status after the reset")


class ReorderItemSelector(BaseModel):
    """One line item selected for a partial reorder.

    The parent order's item is identified by exactly one of
    ``sourceItemId`` (the third-party line id, preferred when present) or
    ``itemIndex`` (0-based index into the parent's ``orderData.items``).
    """
    sourceItemId: Optional[Union[str, int]] = Field(None, description="Parent item's sourceItemId (externalId)")
    itemIndex: Optional[int] = Field(None, ge=0, description="0-based index into the parent order's orderData.items")
    quantity: int = Field(..., ge=1, description="Quantity to reorder; must not exceed the parent item's quantity")

    @model_validator(mode="after")
    def _require_exactly_one_identifier(self):
        has_source_item_id = self.sourceItemId is not None
        has_item_index = self.itemIndex is not None
        if has_source_item_id == has_item_index:
            raise ValueError(
                "Exactly one of sourceItemId or itemIndex must be provided per item"
            )
        return self


class ReorderShipTo(Address):
    """Override shipping address for a reorder (wire format like VFS shipTo).

    Defaults to the parent order's stored delivery address; when provided,
    these fields replace it. The four required fields mirror what the OMS
    address API always returns.
    """
    address1: str = Field(..., description="Street address line 1")
    town: str = Field(..., description="City/Town")
    postcode: str = Field(..., description="Postal code")
    isoCountry: str = Field(..., description="ISO country code (e.g., US)")


class PlatformOrderReorderRequest(BaseModel):
    """Request body for POST /api/platform/orders/{order_id}/reorder.

    ``items`` omitted or empty = full reorder (every parent item at its
    original quantity). Otherwise each selector picks one parent item and
    a quantity (1 .. parent item quantity).
    """
    items: Optional[List[ReorderItemSelector]] = Field(None, description="Partial-reorder item selection; omit/empty for a full reorder")
    shipTo: Optional[ReorderShipTo] = Field(None, description="Optional shipping address override; omit to reuse the parent order's address")


class PlatformOrderReorderResponse(BaseModel):
    """Schema for platform order reorder response."""
    success: bool = Field(True, description="Request success status")
    message: str = Field(..., description="Reorder result message")
    orderId: Optional[str] = Field(None, description="Internal order ID of the newly created reorder")
    sourceOrderId: Optional[str] = Field(None, description="New source order id (RE-{n}-{root source order id})")
    parentSourceOrderId: Optional[str] = Field(None, description="Parent (reworked) order's sourceOrderId")
    status: Optional[str] = Field(None, description="Order status after creation (received)")
    type: Optional[str] = Field("rework", description="Order type (rework)")


class PlatformOrderDeleteResponse(BaseModel):
    """Schema for platform order delete (soft delete) response."""
    success: bool = Field(True, description="Request success status")
    message: str = Field(..., description="Deletion result message")
    orderId: Optional[str] = Field(None, description="Internal order ID of the deleted order")


class PlatformOrderQueryResponse(BaseModel):
    """Schema for platform order QPMN query response."""
    success: bool = Field(True, description="Request success status")
    orderId: Optional[str] = Field(None, description="Internal order ID")
    storeOrderId: Optional[str] = Field(None, description="QPMN store order ID that was queried")
    partnerOrderId: Optional[str] = Field(None, description="QPMN partner order number captured from data.logisticsInfo.orderNumber (set after this query)")
    status: Optional[str] = Field(None, description="Current gateway status of the order")
    data: Optional[Dict[str, Any]] = Field(None, description="QPMN order detail (newest entry matching the order's orderNumber from GET /store/{store_id}/orders)")


class PlatformOrderRefundRequest(BaseModel):
    """Request body for POST /api/platform/orders/{order_id}/refund.

    The refund details are free-form JSON and are accepted in either of
    two shapes:

    * wrapped — ``{"refundData": {...}}`` (the documented field);
    * flat — the details object itself as the body, e.g.
      ``{"isFullRefund": false, "items": [...]}`` (what the platform
      frontend actually sends).

    Flat bodies are collected via ``extra="allow"``; whichever shape the
    caller uses, the details are stored as-is on ``orders.refund``
    together with the audit fields the gateway adds (applied_by /
    applied_at).
    """
    model_config = ConfigDict(extra="allow")

    refundData: Optional[Dict[str, Any]] = Field(None, description="Refund details submitted by the platform frontend (amount, reason, transaction id, ...) — stored as-is in orders.refund; when omitted, the remaining body fields are used as the details (flat form)")


class PlatformOrderRefundResponse(BaseModel):
    """Schema for platform order refund response."""
    success: bool = Field(True, description="Request success status")
    message: str = Field(..., description="Refund result message")
    orderId: Optional[str] = Field(None, description="Internal order ID of the refunded order")
    status: Optional[str] = Field(None, description="Order status after the refund (refunded)")
    refund: Optional[Dict[str, Any]] = Field(None, description="The refund record stored on the order (refundData + applied_by/applied_at)")
    parallelCardsAlerted: int = Field(0, description="Number of active parallel-card orders that were sent the refund alert email")


class PlatformOrderCancelResponse(BaseModel):
    """Schema for platform order cancel response."""
    success: bool = Field(True, description="Request success status")
    message: str = Field(..., description="Cancel result message")
    orderId: Optional[str] = Field(None, description="Internal order ID of the cancelled order")
    status: Optional[str] = Field(None, description="Order status after the cancellation (cancelled)")


class OrdersListResponse(BaseModel):
    """Schema for orders list response."""
    success: bool = Field(..., description="Request success status")
    count: int = Field(..., description="Total number of orders")
    page: int = Field(..., description="Current page number")
    pages: int = Field(..., description="Total number of pages")
    data: List[OrderSummary] = Field(..., description="List of order summaries")


class OrderDetailsResponse(BaseModel):
    """Schema for detailed order response."""
    success: bool = Field(True, description="Request success status")
    order: Optional[FullOrder] = Field(None, description="Complete order details")


class VfsOrderCancelByIdResponse(BaseModel):
    """Response for PUT /api/order/{order_id}/cancel (VFS, by internal id).

    Mirrors the SiteFlow cancel-response shape: the destination/orderData
    objects of the creation response, with the order's cancellation
    outcome — ``destination.id`` is the gateway order_id from the creation
    response's ``_id``; ``orderData.sourceOrderId`` echoes VFS's original
    submitted id; ``orderData.status`` is the resulting status
    ("cancelled")."""
    destination: Dict[str, Any] = Field(..., description="{'name': destination name, 'id': internal order_id}")
    orderData: Dict[str, Any] = Field(..., description="{'sourceOrderId': VFS's original submitted id, 'status': 'cancelled'}")


class SiteFlowErrorDetail(BaseModel):
    """SiteFlow-compatible error detail object."""
    message: str = Field(..., description="Human-readable error message")
    name: str = Field(..., description="Error name/classifier")
    code: int = Field(..., description="HTTP status code")


class SiteFlowErrorResponse(BaseModel):
    """SiteFlow-compatible error response wrapper."""
    success: bool = Field(False, description="Always false for errors")
    error: SiteFlowErrorDetail = Field(..., description="Error detail")


class OrderCreationValidationItem(BaseModel):
    """Single validation error item for order creation errors."""
    path: str = Field(..., description="Dotted path to the invalid field")
    message: str = Field(..., description="Validation error message")


class OrderCreationErrorDetail(BaseModel):
    """Error detail for order creation failures (SiteFlow-compatible)."""
    ofError: bool = Field(True, description="Whether this is an OneFlow error")
    statusCode: int = Field(..., description="HTTP status code")
    code: Optional[int] = Field(None, description="Internal error code")
    message: str = Field(..., description="Human-readable error message")
    validations: Optional[List[OrderCreationValidationItem]] = Field(
        None, description="List of validation errors"
    )
    mongoErr: Optional[bool] = Field(None, description="Whether this is a MongoDB error")


class OrderCreationErrorResponse(BaseModel):
    """Error response for order creation failures (SiteFlow-compatible)."""
    success: bool = Field(False, description="Always false for errors")
    error: OrderCreationErrorDetail = Field(..., description="Error detail")


class OrderStatusShipment(BaseModel):
    """Shipment info for order status response (SiteFlow-compatible)."""
    carrier: Optional[Dict[str, Any]] = Field(None, description="Carrier information (code, service, alias, serviceId)")
    shippedDate: Optional[str] = Field(None, description="Shipped date (ISO-8601)")
    trackingNumber: Optional[str] = Field(None, description="Carrier tracking number")
    trackingUrl: Optional[str] = Field(None, description="Tracking URL")
    status: Optional[str] = Field(None, description="Shipment status")
    shipmentIndex: Optional[int] = Field(None, description="Shipment index")


class OrderStatusResponse(BaseModel):
    """Order status response (SiteFlow-compatible).

    Top-level structure with ``order``, ``orderId``, and ``shipments``.
    """
    order: Dict[str, Any] = Field(..., description="Order details including _id and orderData with status")
    orderId: Optional[str] = Field(None, description="Order ID (same as order._id)")
    shipments: Optional[List[OrderStatusShipment]] = Field(None, description="Shipment details including carrier and tracking info")


class OrderUpdateRequest(BaseModel):
    """Schema for order update request.

    Only fields provided will be updated. The order must be in a cancellable
    state (received, pending, validated, coolingoff, processing, failed,
    errored) to allow updates.
    """
    destination: Optional[Destination] = Field(None, description="Updated destination information")
    orderData: Optional[OrderData] = Field(None, description="Updated order data (replaces existing)")


class OrderUpdateResponse(BaseModel):
    """Schema for order update response."""
    success: bool = Field(True, description="Update success status")
    message: str = Field("Order updated successfully", description="Update message")
    order: Optional[FullOrder] = Field(None, description="Updated order details")
    cancelledOrderId: Optional[str] = Field(
        None,
        description="Order ID of the cancelled original order, present only for content updates (cancel + recreate)",
    )


# ---------------------------------------------------------------------------
# OMS cancel / return APIs (/api/oms/*, app/api/oms.py)
# ---------------------------------------------------------------------------

class OMSOrderCancelRequest(BaseModel):
    """Request body for POST /api/oms/order/{source_order_id}/cancel."""
    reason: Optional[str] = Field(None, description="Cancellation reason reported by OMS")


class OMSReturnItem(BaseModel):
    """One product line of a partial return (``isFullReturn=false``)."""
    sku: str = Field(..., description="Product SKU being returned")
    quantity: int = Field(..., ge=1, description="Quantity of this SKU being returned")


class OMSOrderReturnRequest(BaseModel):
    """Request body for POST /api/oms/order/{source_order_id}/return.

    Only SHIPPED orders can initiate a return. When ``isFullReturn`` is
    false, ``items`` must list the returned products (SKU + quantity,
    multiple lines allowed).
    """
    reason: str = Field(..., description="Return reason reported by OMS")
    isFullReturn: bool = Field(
        True,
        description="Whether the whole order is returned (true) or only part of it (false). Defaults to true",
    )
    items: Optional[List[OMSReturnItem]] = Field(
        None,
        description="Returned products (SKU + quantity, multiple lines allowed); required when isFullReturn is false",
    )
    trackingNumber: Optional[str] = Field(None, description="Tracking number of the return shipment")
    carrierName: Optional[str] = Field(None, description="Carrier handling the return shipment")
    trackingUrl: Optional[str] = Field(None, description="Tracking URL of the return shipment")

    @model_validator(mode="after")
    def _require_items_for_partial_return(self) -> "OMSOrderReturnRequest":
        """A partial return must say what is being returned."""
        if not self.isFullReturn and not self.items:
            raise ValueError(
                "items (product SKU + quantity, at least one line) are required "
                "when isFullReturn is false"
            )
        return self


class OMSOrderActionResponse(BaseModel):
    """Response for the OMS cancel / return APIs."""
    success: bool = Field(True, description="Operation success status")
    message: str = Field(..., description="Human-readable result message")
    order_id: Optional[str] = Field(None, description="Internal order ID of the affected order")
    source_order_id: Optional[str] = Field(None, description="External sourceOrderId the request addressed")
    status: Optional[str] = Field(None, description="Order status after the operation")


class OMSAmbiguousOrderCandidate(BaseModel):
    """One active order sharing an ambiguous sourceOrderId."""
    order_id: str = Field(..., description="Internal order ID")
    store_id: Optional[str] = Field(None, description="Store the order belongs to")
    status: str = Field(..., description="Current order status")


class OMSAmbiguousErrorDetail(SiteFlowErrorDetail):
    """SiteFlow error detail extended with candidate orders for a 409
    ambiguous-sourceOrderId rejection."""
    candidates: Optional[List[OMSAmbiguousOrderCandidate]] = Field(
        None,
        description="Active orders sharing the requested sourceOrderId",
    )


class OMSAmbiguousErrorResponse(BaseModel):
    """409 response when multiple active orders share a sourceOrderId."""
    success: bool = Field(False, description="Always false for errors")
    error: OMSAmbiguousErrorDetail = Field(..., description="Error detail with candidate orders")
