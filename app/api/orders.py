from fastapi import APIRouter, HTTPException, Query, status, Depends
from fastapi import Request
from fastapi.responses import JSONResponse
from sqlmodel import Session, select
from typing import Any, Dict, Optional, List
from datetime import datetime, timezone
import json
import logging
import base64
import httpx
import re
from urllib.parse import quote

logger = logging.getLogger(__name__)
from app.core.config import settings

from app.core.database import get_session
from app.models.order import Order, OrderStatus, OrderType
from app.models.product import Product
from app.schemas.order import (
    OrderValidationRequest,
    OrderValidationResponse,
    OrderSubmissionRequest,
    OrderSubmissionResponse,
    OrderCreationErrorResponse,
    OrdersListResponse,
    OrderSummary,
    OrderStatusResponse,
    OrderStatusShipment,
    VfsOrderCancelByIdResponse,
    FullOrder,
    OrderUpdateRequest,
    OrderUpdateResponse,
    PlatformOrdersListResponse,
    PlatformOrderSummary,
    PlatformOrderDetailsResponse,
    PlatformFullOrder,
    PlatformShipment,
    ParallelCardShipment,
    MaskedAddress,
    SiteFlowErrorResponse,
    PlatformOrderRepublishResponse,
    PlatformOrderReorderRequest,
    PlatformOrderReorderResponse,
    PlatformOrderDeleteResponse,
    PlatformOrderQueryResponse,
    PlatformOrderRefundRequest,
    PlatformOrderRefundResponse,
    PlatformOrderCancelResponse,
)
from app.core.auth_oneflow import verify_oneflow_auth, get_client_store_id
from app.core.auth_jwt import get_current_user, resolve_scoped_store_id, require_editor_or_above
from app.models.user import User
from app.models.address import Address as AddressModel, AddressType
from app.models.shipment import OrderShipment
from app.models.webhook_log import WebhookLog, WebhookDirection
from app.services.order import (
    order_service,
    OrderNotCancellableError,
    OrderNotRefundableError,
    QPMNCancelError,
    ReorderValidationError,
    ReorderConflictError,
    UPDATABLE_STATUSES,
    DELETABLE_STATUSES,
    REPUBLISHABLE_STATUSES,
    REORDERABLE_PARENT_STATUSES,
    parse_parallel_card_id,
    parallel_card_item_barcode,
    detect_parallel_card_pack_type,
    resolve_packtype_parallel_card,
)
from app.services.client import client_service
from app.services.order_notifications import (
    enqueue_status_change_email,
    enqueue_parallel_card_refund_email,
    record_status_change,
)
from app.services.sku_matching import find_sku_by_ref
from app.services.oss import oss_service
from app.tasks.orders import publish_order

router = APIRouter(
    prefix="/api",
    tags=["Orders"],
    dependencies=[Depends(verify_oneflow_auth)],
)


def _log_request(endpoint: str, request_body: dict, http_request: Optional[Request] = None):
    """Log request body — and, when the FastAPI request is given, its
    headers — when DEBUG is enabled (VFS-side signing diagnostics: the
    x-oneflow-* headers land in the log too)."""
    if settings.DEBUG:
        logger.info(
            "[Orders] %s | Request: %s",
            endpoint,
            json.dumps(request_body, ensure_ascii=False, default=str),
        )
        if http_request is not None:
            logger.info(
                "[Orders] %s | Request headers: %s",
                endpoint,
                dict(http_request.headers),
            )


def _log_response(endpoint: str, response: dict):
    """Log response body when DEBUG is enabled."""
    if settings.DEBUG:
        logger.info(
            "[Orders] %s | Response: %s",
            endpoint,
            json.dumps(response, ensure_ascii=False, default=str),
        )


# Endpoint label for POST /api/order, reused in DEBUG request/response logs
_POST_ORDER_ENDPOINT = "POST /order"

# VFS submits base orders as "<OMS order no>_S<shipment id>" (e.g.
# "UAT202612011126220001_S1000008"); the OMS order number is guaranteed to
# contain no "-digit"/"_digit" tail, so the "_S<digits>" suffix is
# unambiguous.
_VFS_SHIPMENT_SUFFIX_RE = re.compile(r"^(.+)_S(\d+)$")


def _strip_vfs_shipment_suffix(source_order_id: str) -> str:
    """Return the main part of a VFS-submitted sourceOrderId.

    Base orders are stored under the OMS order number (suffix stripped), so
    design-change re-submissions (new shipment suffix, same OMS number) land
    on the same source_order_id and duplicate detection compares the main
    part. Parallel-card ids (matched by ``parse_parallel_card_id``) keep
    their full id — the version and shipping segments are load-bearing. Ids
    without a ``_S<digits>`` tail pass through unchanged; the raw submitted
    id stays available inside ``order_data``.
    """
    if parse_parallel_card_id(source_order_id):
        return source_order_id
    match = _VFS_SHIPMENT_SUFFIX_RE.match(source_order_id)
    return match.group(1) if match else source_order_id


def _find_order_for_vfs_cancel(
    session: Session,
    source_account: str,
    source_order_id: str,
    store_id: Optional[str],
) -> Optional[Order]:
    """Resolve the cancel target for the VFS SiteFlow cancel endpoint.

    Two-step lookup honouring the intake normalization
    (``_strip_vfs_shipment_suffix``): current orders are stored under the
    main part (legacy rows under the full id), so

    1. try the id exactly as submitted — live rows first, cancelled rows
       second (so an already-cancelled order keeps yielding the historical
       409 "status does not allow cancellation" instead of 404);
    2. when nothing matches, retry with the main part. A row found this way
       must carry the submitted id in ``order_data["sourceOrderId"]`` (the
       raw VFS submission with its shipment suffix is preserved there):
       a mismatch means the requested shipment's order does not exist —
       e.g. a design change created a new shipment order — and the cancel
       must not touch the live order of another shipment, so the lookup
       returns None (the endpoint reports 404 not found).
    """
    def _lookup(order_id: str, live_only: bool) -> Optional[Order]:
        query = select(Order).where(
            (Order.source_account == source_account)
            & (Order.source_order_id == order_id)
        )
        if live_only:
            query = query.where(Order.status != OrderStatus.CANCELLED)
        if store_id:
            query = query.where(Order.store_id == store_id)
        return session.exec(query).first()

    order = _lookup(source_order_id, live_only=True) or _lookup(source_order_id, live_only=False)
    if order is not None:
        return order

    main_id = _strip_vfs_shipment_suffix(source_order_id)
    if main_id == source_order_id:
        return None
    order = _lookup(main_id, live_only=True) or _lookup(main_id, live_only=False)
    if order is None:
        return None
    submitted_id = (order.order_data or {}).get("sourceOrderId")
    if submitted_id != source_order_id:
        logger.info(
            "[PUT /order/cancel] Order found via main part '%s' but its "
            "order_data.sourceOrderId '%s' != requested '%s' — different "
            "shipment, treating as not found",
            main_id, submitted_id, source_order_id,
        )
        return None
    return order


# Mapping from internal OrderStatus to external status exposed via API.
# COOLING_OFF maps to "dataready" like VALIDATED/PROCESSING — it is an
# internal-only stage (client cooling-off period) never surfaced to OMS/VFS.
# RETURNING / RETURN_COMPLETED likewise stay internal from VFS's point of
# view (returns are initiated via the OMS return API, VFS is not part of
# that flow) — both surface as "shipped", the status the order had before
# the return started. OMS still receives the real values via API-002
# (OMS_STATUS_MAP). REFUNDED follows the same rule: the refund is a
# platform/OMS-side after-sales action, so external queries keep surfacing
# the pre-refund "shipped" state.
_EXTERNAL_STATUS_MAP: dict = {
    OrderStatus.RECEIVED: "received",
    OrderStatus.PENDING: "received",
    OrderStatus.VALIDATED: "dataready",
    OrderStatus.COOLING_OFF: "dataready",
    OrderStatus.PROCESSING: "dataready",
    OrderStatus.PRINTREADY: "printready",
    OrderStatus.PRINTED: "printed",
    OrderStatus.PRODUCED: "produced",
    OrderStatus.SHIPPED: "shipped",
    OrderStatus.RETURNING: "shipped",
    OrderStatus.RETURN_COMPLETED: "shipped",
    OrderStatus.REFUNDED: "shipped",
    OrderStatus.ERRORED: "error",
    OrderStatus.CANCELLED: "cancelled",
    OrderStatus.FAILED: "error",
}


def _enrich_order_data_with_status(order_data: Optional[dict], status: OrderStatus) -> Optional[dict]:
    """Return a copy of *order_data* with ``status`` injected as external value."""
    if order_data is None:
        return {"status": _EXTERNAL_STATUS_MAP.get(status, status.value)}
    enriched = dict(order_data)
    enriched["status"] = _EXTERNAL_STATUS_MAP.get(status, status.value)
    return enriched


def _with_parallel_card_barcodes(order_data: Optional[dict], barcode: Optional[str]) -> Optional[dict]:
    """Return a copy of *order_data* with item barcodes injected.

    Parallel-card orders submit ``supplierStockNo = barcode + zero padding +
    item index, fixed 15 digits`` (e.g. ``"4935768626" -> "493576862600001"``)
    to QPMN; the status response exposes the same value as ``items[].barcode``.
    Items are copied so the DB-backed ``order_data`` object stays untouched.
    """
    if not barcode or not isinstance(order_data, dict):
        return order_data
    items = order_data.get("items")
    if not isinstance(items, list) or not items:
        return order_data
    enriched = dict(order_data)
    enriched["items"] = [
        {**item, "barcode": parallel_card_item_barcode(barcode, idx)} if isinstance(item, dict) else item
        for idx, item in enumerate(items, start=1)
    ]
    return enriched


def _parallel_parent_refs(session: Session, order: Order) -> tuple:
    """Return ``(parent_order_id, parent_source_order_id, parent_store_order_id)``

    For a parallel-card order the refs point at its base card (resolved from
    the id); for a rework order they come from the ``order_data.rework``
    metadata written at creation (the order this one redoes). Base-card
    orders / missing parents yield all ``None``.
    """
    if order.type == OrderType.REWORK:
        # The "rework" metadata key was renamed from "reorder" before
        # release — read the new key first, fall back to the old one for
        # rows created before the rename.
        data = order.order_data or {}
        meta = data.get("rework") or data.get("reorder") or {}
        return (
            meta.get("parent_order_id"),
            meta.get("parent_source_order_id"),
            meta.get("parent_store_order_id"),
        )
    if order.type != OrderType.PARALLEL_CARD:
        return (None, None, None)
    parent = order_service.find_parallel_card_parent(
        session, order.source_order_id, store_id=order.store_id
    )
    if not parent:
        return (None, None, None)
    return (parent.order_id, parent.source_order_id, parent.store_order_id)


def _parallel_parent_refund(session: Session, order: Order) -> Optional[Dict[str, Any]]:
    """The base card order's refund record for a parallel-card order.

    The platform frontend's cancel-shipment confirmation dialog on a
    parallel-card order page shows this record ("the base card has been
    refunded with ...") before the user confirms the cancel. Non
    parallel-card orders / missing / un-refunded parents yield ``None``.
    """
    if order.type != OrderType.PARALLEL_CARD:
        return None
    parent = order_service.find_parallel_card_parent(
        session, order.source_order_id, store_id=order.store_id
    )
    return parent.refund if parent else None


# Internal keys stored in the DB ``source`` JSON column that are not part of
# the SiteFlow ``source`` object and should be stripped from API responses.
_INTERNAL_SOURCE_KEYS = {"submitted_at"}


def _clean_source(source: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Remove internal-only keys from the ``source`` dict."""
    if not source or not isinstance(source, dict):
        return source
    return {k: v for k, v in source.items() if k not in _INTERNAL_SOURCE_KEYS}


def _strip_none(obj: Any) -> Any:
    """Recursively remove ``None`` values from dicts and lists.

    SiteFlow responses never include null-valued fields, so we prune them
    before returning order data to keep responses clean.
    """
    if isinstance(obj, dict):
        return {k: _strip_none(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_strip_none(item) for item in obj]
    return obj


def _mask_pii(value: Optional[str], visible_chars: int = 2) -> Optional[str]:
    """Mask a PII string, keeping only the first *visible_chars* characters."""
    if not value:
        return value
    if len(value) <= visible_chars:
        return value[0] + "***"
    return value[:visible_chars] + "***"


def _mask_email(email: Optional[str]) -> Optional[str]:
    """Mask email: show first 2 chars of local part, mask the rest."""
    if not email:
        return email
    local, _, domain = email.partition("@")
    if not domain:
        return email
    return _mask_pii(local, 2) + "@" + domain


def _mask_postcode(postcode: Optional[str]) -> Optional[str]:
    """Mask postcode: keep first 3 chars."""
    if not postcode:
        return postcode
    if len(postcode) <= 3:
        return postcode[0] + "***"
    return postcode[:3] + "***"


def _build_masked_address(addr: AddressModel) -> MaskedAddress:
    """Build a MaskedAddress from an Address model instance."""
    return MaskedAddress(
        first_name=_mask_pii(addr.first_name, 2),
        last_name=_mask_pii(addr.last_name, 2),
        phone=_mask_pii(addr.phone, 4),
        mobile=_mask_pii(addr.mobile, 4),
        email=_mask_email(addr.email),
        address1=_mask_pii(addr.address1, 4),
        address2=_mask_pii(addr.address2, 4),
        postcode=_mask_postcode(addr.postcode),
        city=addr.city,
        state=addr.state,
        country=addr.country,
        company=_mask_pii(addr.company, 3),
    )


def is_file_accessible(url: str) -> bool:
    """
    Check whether a file URL is reachable without downloading its full content.

    Tries a lightweight HEAD request first and falls back to a streamed GET for
    servers that do not support HEAD. A 2xx/3xx response is treated as accessible.
    """
    try:
        with httpx.Client(timeout=10.0, follow_redirects=True) as client:
            response = client.head(url)
            # Some servers (and presigned OSS URLs) do not allow HEAD.
            if response.status_code in (403, 405, 501):
                with client.stream("GET", url) as stream_response:
                    return stream_response.status_code < 400
            return response.status_code < 400
    except Exception as exc:
        logger.warning(f"[validate_order] File accessibility check failed for {url}: {exc}")
        return False


def _validation_failed(validations: List[Dict[str, str]]) -> JSONResponse:
    """Build a SiteFlow-compatible 400 "Validation Failed" rejection."""
    error_resp = OrderCreationErrorResponse(
        error={
            "ofError": True,
            "statusCode": 400,
            "code": 208,
            "message": "Validation Failed",
            "validations": validations,
            "mongoErr": True,
        }
    )
    _log_response(_POST_ORDER_ENDPOINT, error_resp.model_dump())
    return JSONResponse(
        status_code=400,
        content=error_resp.model_dump(),
    )


def _duplicate_source_order_id(message: str = "Source Order ID already exists") -> JSONResponse:
    """Build the SiteFlow-compatible 400 "id already exists" rejection (the
    duplicate-id twin of ``_validation_failed``)."""
    return _validation_failed([{
        "path": "orderData.sourceOrderId",
        "message": message,
    }])


@router.post("/order/validate", response_model=OrderValidationResponse)
def validate_order(
    request: OrderValidationRequest,
    http_request: Request,
    session: Session = Depends(get_session),
    store_id: Optional[str] = Depends(get_client_store_id),
):
    """
    Validate an Order - Submits an order for validation without actually creating it.

    This endpoint checks if the order data is valid, including:
    - Valid SKU codes
    - Required components present
    - Valid shipping information
    - File accessibility (if fetch=true)

    Parallel-card submissions (legacy id format OR the 2026-12 packType
    rule: base-shaped sourceOrderId + items[].components[].attributes
    .packType == PARALLEL_CARD_PACK_TYPE) skip items/shipments validation
    — same as submit_order — and the duplicate check keys on the
    constructed stored id ("{base}-{version}_S{shipping}") for packType
    cards, so validation predicts the submit outcome.

    Returns validation result without persisting the order.
    """
    _log_request("POST /order/validate", request.model_dump(), http_request=http_request)

    # Release-platform routing (stage testing): sourceOrderId carrying the
    # configured marker validates against the simulated-production client's
    # SKUs and duplicate namespace.
    try:
        release_store_id = client_service.resolve_release_routing(
            request.orderData.sourceOrderId
        )
    except ValueError as routing_err:
        raise HTTPException(status_code=400, detail=str(routing_err))
    if release_store_id:
        store_id = release_store_id

    def _error(loc: list, msg: str, error_type: str, input_value=None) -> dict:
        """Build one error object matching FastAPI's standard validation error shape."""
        return {
            "loc": ["body"] + loc,
            "msg": msg,
            "type": error_type,
            "input": input_value,
        }

    # Perform validation logic
    validation_errors: list = []

    # NEW parallel-card rule (2026-12): same detection as submit_order —
    # a base-shaped sourceOrderId (no "{sep}{version}" segment) plus any
    # items[].components[].attributes.packType ==
    # PARALLEL_CARD_PACK_TYPE ("P99") marks a parallel card. Runs BEFORE
    # the duplicate check: the stripped base id equals the base card's
    # stored id and would flag a false duplicate; when the card resolves,
    # the duplicate key becomes the constructed stored id
    # ("{base}-{version}_S{shipping}"). A failed resolution is reported
    # as the same reason the submission would be rejected for —
    # validation must predict the submit outcome.
    packtype_parallel = None
    if (
        not parse_parallel_card_id(request.orderData.sourceOrderId)
        and detect_parallel_card_pack_type(request.orderData.items)
    ):
        packtype_parallel = resolve_packtype_parallel_card(
            session,
            request.orderData.sourceOrderId,
            store_id=store_id,
        )
        if not packtype_parallel["ok"]:
            logger.warning(
                "[validate_order] Parallel card submission '%s' rejected: %s",
                request.orderData.sourceOrderId, packtype_parallel["error"],
            )
            validation_errors.append(
                _error(
                    ["orderData", "sourceOrderId"],
                    packtype_parallel["error"],
                    "value_error",
                    request.orderData.sourceOrderId,
                )
            )
        else:
            logger.info(
                "[validate_order] Parallel card detected via packType "
                "'%s': sourceOrderId '%s' would be stored as '%s' (version %s, base %s)",
                settings.PARALLEL_CARD_PACK_TYPE,
                request.orderData.sourceOrderId,
                packtype_parallel["stored_id"],
                packtype_parallel["version"],
                packtype_parallel["base_id"],
            )

    # Check for duplicate source_order_id, comparing the main part of the
    # submitted id (VFS "_S<shipment>" suffix stripped — same rule as
    # submit_order, so validation predicts the submit outcome). A resolved
    # packType parallel card keys on its constructed stored id instead. A
    # packType submission that FAILED to resolve already carries its
    # actionable error (order already exists / unknown base / no suffix)
    # — the base-card duplicate check is skipped so it does not add a
    # misleading second "Source Order ID already exists" hit against the
    # base card itself.
    # CANCELLED/ERRORED orders are excluded — see order_service.check_duplicate.
    if packtype_parallel is None or packtype_parallel["ok"]:
        duplicate_key = (
            packtype_parallel["stored_id"]
            if packtype_parallel
            else _strip_vfs_shipment_suffix(request.orderData.sourceOrderId)
        )
        existing_order = order_service.check_duplicate(
            session,
            source_order_id=duplicate_key,
            store_id=store_id,
        )
        if existing_order:
            validation_errors.append(
                _error(
                    ["orderData", "sourceOrderId"],
                    "Source Order ID already exists",
                    "value_error",
                    request.orderData.sourceOrderId,
                )
            )

    # Parallel-card detection, legacy rule: a sourceOrderId of the form
    # "aaaaaaa[-_]b_Sccccc" (base-card id + "-"/"_" + version + "_S" +
    # shipping number, e.g. "CN-TEST20260811-1_S1055552" or
    # "IVAN-TEST-0004_1_S10098923"). When the base-card part matches an
    # existing order in the same store, items/shipments validation is
    # skipped entirely. (New-rule packType cards were resolved above.)
    if packtype_parallel and packtype_parallel["ok"]:
        parallel_parent = packtype_parallel["parent"]
        logger.info(
            "[validate_order] Parallel card order detected: sourceOrderId '%s' "
            "matches base card order %s ('%s', version %s, shipping %s) — skipping items/shipments validation",
            packtype_parallel["stored_id"],
            parallel_parent.order_id,
            parallel_parent.source_order_id,
            packtype_parallel["version"],
            packtype_parallel["shipping"],
        )
    else:
        parallel_parent = order_service.find_parallel_card_parent(
            session,
            source_order_id=request.orderData.sourceOrderId,
            store_id=store_id,
        )
    if packtype_parallel is None and parallel_parent:
        _, version, shipping_no = parse_parallel_card_id(request.orderData.sourceOrderId)
        logger.info(
            "[validate_order] Parallel card order detected: sourceOrderId '%s' "
            "matches base card order %s ('%s', version %s, shipping %s) — skipping items/shipments validation",
            request.orderData.sourceOrderId,
            parallel_parent.order_id,
            parallel_parent.source_order_id,
            version,
            shipping_no,
        )

    # Items/shipments validation is skipped for parallel-card submissions
    # — both rules: a resolved card (parallel_parent set) AND a packType
    # submission that failed to resolve (the sourceOrderId error above is
    # the actionable one; SKU errors on a parallel-card payload would only
    # mislead, since submit_order skips them too).
    if not parallel_parent and packtype_parallel is None:
        # Validate items
        for idx, item in enumerate(request.orderData.items):
            item_loc = ["orderData", "items", idx]

            # Check if SKU is provided and refers to a valid, active SKU
            if not item.sku:
                validation_errors.append(
                    _error(item_loc + ["sku"], "SKU is required for all items", "missing")
                )
            else:
                # Look up the SKU by its third-party platform code (source_sku,
                # a regex pattern), scoped to the client's store if set
                existing_sku = find_sku_by_ref(
                    session, item.sku, active_only=True, store_id=store_id
                )

                if not existing_sku:
                    validation_errors.append(
                        _error(item_loc + ["sku"], "Invalid or inactive SKU", "value_error", item.sku)
                    )
                else:
                    # Ensure all components marked as required on the product are present
                    product = session.exec(
                        select(Product).where(
                            Product.product_id == existing_sku.product_id
                        )
                    ).first()

                    if product and product.components:
                        provided_codes = {
                            component.code for component in (item.components or [])
                        }
                        for product_component in product.components:
                            required_code = product_component.get("code")
                            if product_component.get("required") and (
                                required_code not in provided_codes
                            ):
                                validation_errors.append(
                                    _error(
                                        item_loc + ["components"],
                                        f"Missing required component '{required_code}'",
                                        "missing",
                                        sorted(provided_codes),
                                    )
                                )

            # Validate components
            if item.components:
                for cidx, component in enumerate(item.components):
                    component_loc = item_loc + ["components", cidx, "path"]
                    if component.fetch:
                        if not component.path:
                            validation_errors.append(
                                _error(component_loc, "Path required when fetch=true", "missing")
                            )
                        elif not is_file_accessible(component.path):
                            validation_errors.append(
                                _error(component_loc, "File not accessible", "value_error", component.path)
                            )

        # Validate shipments
        if request.orderData.shipments:
            for sidx, shipment in enumerate(request.orderData.shipments):
                shipment_loc = ["orderData", "shipments", sidx, "shipTo"]
                if shipment.shipTo:
                    if not shipment.shipTo.name and not shipment.shipTo.companyName:
                        validation_errors.append(
                            _error(shipment_loc, "Either name or companyName required", "missing")
                        )
                    if not shipment.shipTo.isoCountry:
                        validation_errors.append(
                            _error(shipment_loc + ["isoCountry"], "isoCountry is required", "missing")
                        )

    # If there are validation errors, respond in VFS's expected shape:
    # {"success": false, "error": {"message": "...", "name": "...", "code": 422}}
    if validation_errors:
        message = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'][1:])}: {e['msg']}" for e in validation_errors
        )
        raise _siteflow_error(message, "ValidationError", status.HTTP_422_UNPROCESSABLE_CONTENT)

    # Validation successful - VFS requires orderData at the top level.
    resp = OrderValidationResponse(orderData=request.orderData.model_dump())
    _log_response("POST /order/validate", resp.model_dump())
    return resp


@router.post(
    "/order",
    response_model=OrderSubmissionResponse,
    responses={
        400: {
            "description": "Validation failed — duplicate sourceOrderId detected.",
            "content": {
                "application/json": {
                    "example": {
                        "success": False,
                        "error": {
                            "ofError": True,
                            "statusCode": 400,
                            "code": 208,
                            "message": "Validation Failed",
                            "validations": [
                                {
                                    "path": "orderData.sourceOrderId",
                                    "message": "Source Order ID already exists",
                                }
                            ],
                            "mongoErr": True,
                        }
                    }
                }
            },
        },
        422: {
            "description": "Request body validation failed.",
            "content": {
                "application/json": {
                    "example": {
                        "success": False,
                        "error": {
                            "ofError": True,
                            "statusCode": 422,
                            "message": "Validation Failed",
                            "validations": [
                                {
                                    "path": "orderData.sourceOrderId",
                                    "message": "Field required",
                                }
                            ],
                        }
                    }
                }
            },
        },
        500: {
            "description": "Internal server error during order submission.",
            "content": {
                "application/json": {
                    "example": {
                        "success": False,
                        "error": {
                            "ofError": True,
                            "statusCode": 500,
                            "message": "Order submission failed: internal error",
                        }
                    }
                }
            },
        },
    },
)
def submit_order(
    request: OrderSubmissionRequest,
    http_request: Request,
    session: Session = Depends(get_session),
    store_id: Optional[str] = Depends(get_client_store_id),
):
    """
    Submit an Order - Submits a new print order.

    Creates a new order in the system with the provided data.
    The order payload is uploaded to OSS as a JSON file and a pre-signed
    download URL is included in the response.
    The order is associated with the authenticated client's store.

    **Duplicate detection:** If an order with the same `source_order_id` already
    exists for this store, the API returns HTTP **400** with a SiteFlow-compatible
    error response.

    **VFS shipment suffix:** VFS submits base orders as
    `<OMS order no>_S<shipment id>` (e.g. `UAT202612011126220001_S1000008`).
    The `_S<digits>` suffix is stripped at intake, so the order is stored
    under the OMS order number (the "main part"; the raw submitted id stays
    in `order_data`). Design-change re-submissions therefore compare the
    main part: a new shipment id under an OMS number whose order is not yet
    cancelled is rejected as a duplicate, while a cancelled predecessor
    frees the id. Parallel-card ids (`aaaaaaa[-_]b_Sccccc`) keep their full
    id — the version and shipping segments are load-bearing.

    **SKU validation:** Every item's `sku` must resolve to an active SKU in the
    client's store via its `source_sku` pattern (exact or regex match, same
    rule as POST /order/validate). Unresolvable SKUs yield HTTP **400** with a
    SiteFlow-compatible validation error. Skipped for parallel card orders.

    **File accessibility:** Every item component with `fetch=true` must point
    to a reachable URL (lightweight HEAD/streamed-GET probe, same rule as
    POST /order/validate). Unreachable files yield HTTP **400** with a
    SiteFlow-compatible validation error listing the offending component
    paths. Skipped for parallel card orders.

    **Parallel card orders:** Two submission formats are recognised.

    *Legacy format* — `sourceOrderId` follows `aaaaaaa[-_]b_Sccccc` —
    `aaaaaaa` being the `sourceOrderId` of an existing base card order, `b`
    a version number (separated by `-` or `_`) and `ccccc` a shipping
    number, e.g. `CN-TEST20260811-1_S1055552` or `IVAN-TEST-0004_1_S10098923`.
    Submitting version N (N >= 2) requires the previous version (same base
    card, same shipping number) to already exist and be cancelled; a missing
    previous version is rejected ("was not submitted"), and an active
    previous version is rejected ("still being processed").

    *New format (2026-12 rule)* — VFS submits the parallel card with a
    `sourceOrderId` identical in shape to a base card (`aaaaaaa_Sccccc`,
    no version segment) and marks it via any
    `items[].components[].attributes.packType` equal to
    `PARALLEL_CARD_PACK_TYPE` ("P99", configurable via environment). The
    gateway stores the card under `aaaaaaa-{version}_Sccccc` where
    `version` is the sequential count of the base card's parallel cards
    (max existing version + 1) — the same stored-id shape as the legacy
    format, so parent lookups, cascade cancels, refund alerts and the OMS
    `orderNo` tail (which keeps reporting the full tailed id) work
    identically. The submission must carry the `_S<shipment>` suffix and
    reference an existing active base card order in the same store;
    otherwise it is rejected with HTTP **400**. Retrying the same
    submission (same base + shipment number) is rejected as a duplicate.

    In both formats `items` and `shipments` in the payload are not
    validated. Parallel card payloads still carry items — the schema-level
    requirement (at least one item) is unchanged. The base card lookup is
    store-scoped, so a parallel card must reference a base card order from
    the same store. If the id matches the parallel-card format but no base
    card order exists, the request is rejected with HTTP **400**
    (SiteFlow-compatible validation error).
    """
    _log_request(_POST_ORDER_ENDPOINT, request.model_dump(), http_request=http_request)
    # Release-platform routing (stage testing): sourceOrderId carrying the
    # configured marker is created under the simulated-production client —
    # uploads, SKU matching, push and all follow-up QPMN calls then run
    # against the release platform (see client_service.get_qpmn_urls).
    try:
        release_store_id = client_service.resolve_release_routing(
            request.orderData.sourceOrderId
        )
    except ValueError as routing_err:
        error_resp = OrderCreationErrorResponse(
            error={
                "ofError": True,
                "statusCode": 400,
                "code": 400,
                "message": str(routing_err),
            }
        )
        _log_response(_POST_ORDER_ENDPOINT, error_resp.model_dump())
        return JSONResponse(status_code=400, content=error_resp.model_dump())
    if release_store_id:
        store_id = release_store_id
    try:
        # VFS submits base orders as "<OMS order no>_S<shipment id>" —
        # normalize to the main part so duplicate detection and the stored
        # source_order_id both key on the OMS order number: a design-change
        # re-submission (new shipment suffix, same OMS number) lands on the
        # same id and is rejected while the old order is not cancelled.
        # Parallel-card ids keep their full id; the raw submission stays in
        # order_data.
        source_order_id = _strip_vfs_shipment_suffix(request.orderData.sourceOrderId)
        if source_order_id != request.orderData.sourceOrderId:
            logger.info(
                "[submit_order] VFS sourceOrderId '%s' normalized to main part '%s'",
                request.orderData.sourceOrderId, source_order_id,
            )

        # NEW parallel-card rule (2026-12): VFS now submits parallel cards
        # with a sourceOrderId identical in shape to a base card
        # ("<base>_S<shipment>", no "{sep}{version}" segment), marking them
        # via items[].components[].attributes.packType ==
        # PARALLEL_CARD_PACK_TYPE ("P99"). Only ids WITHOUT the legacy
        # version segment reach this branch (the legacy format below stays
        # fully supported for compatibility) — and it must run BEFORE the
        # duplicate check: the stripped base id equals the base card's
        # stored id, so the normal base-order idempotency check would
        # reject the parallel card outright. The stored id is rebuilt as
        # "{base}-{version}_S{shipping}" (version = the base's sequential
        # parallel-card count), keeping every downstream rule on the legacy
        # stored-id format; status notifications then carry the full tailed
        # id exactly as before (oms_notification_order_no).
        packtype_parallel = None
        if (
            not parse_parallel_card_id(request.orderData.sourceOrderId)
            and detect_parallel_card_pack_type(request.orderData.items)
        ):
            packtype_parallel = resolve_packtype_parallel_card(
                session,
                request.orderData.sourceOrderId,
                store_id=store_id,
            )
            if not packtype_parallel["ok"]:
                if packtype_parallel["kind"] == "duplicate":
                    logger.warning(
                        "[submit_order] Parallel card submission '%s' rejected: %s",
                        request.orderData.sourceOrderId, packtype_parallel["error"],
                    )
                    return _duplicate_source_order_id(packtype_parallel["error"])
                logger.warning(
                    "[submit_order] Parallel card submission '%s' rejected: %s",
                    request.orderData.sourceOrderId, packtype_parallel["error"],
                )
                return _validation_failed([{
                    "path": "orderData.sourceOrderId",
                    "message": packtype_parallel["error"],
                }])
            source_order_id = packtype_parallel["stored_id"]
            logger.info(
                "[submit_order] Parallel card detected via packType "
                "'%s': sourceOrderId '%s' stored as '%s' (version %s, base %s)",
                settings.PARALLEL_CARD_PACK_TYPE,
                request.orderData.sourceOrderId,
                source_order_id,
                packtype_parallel["version"],
                packtype_parallel["base_id"],
            )

        # Check for duplicate (idempotency)
        existing_order = order_service.check_duplicate(
            session,
            source_order_id=source_order_id,
            store_id=store_id,
        )
        if existing_order:
            error_resp = OrderCreationErrorResponse(
                error={
                    "ofError": True,
                    "statusCode": 400,
                    "code": 208,
                    "message": "Validation Failed",
                    "validations": [
                        {
                            "path": "orderData.sourceOrderId",
                            "message": "Source Order ID already exists",
                        }
                    ],
                    "mongoErr": True,
                }
            )
            _log_response(_POST_ORDER_ENDPOINT, error_resp.model_dump())
            return JSONResponse(
                status_code=400,
                content=error_resp.model_dump(),
            )

        # Parallel-card detection, legacy rule: a sourceOrderId of the form
        # "aaaaaaa[-_]b_Sccccc" (base-card id + "-"/"_" + version + "_S" +
        # shipping number, e.g. "CN-TEST20260811-1_S1055552" or
        # "IVAN-TEST-0004_1_S10098923"). When the base-card part matches an
        # existing order in the same store, items/shipments validation is
        # skipped entirely — the payload itself still carries items
        # (schema-level requirement). A sourceOrderId that follows the
        # pattern but has no matching base card order is rejected.
        # (New-rule packType cards were already resolved above and carry
        # their parent in packtype_parallel.)
        parallel_card_parts = parse_parallel_card_id(request.orderData.sourceOrderId)
        if packtype_parallel is not None:
            parallel_parent = packtype_parallel["parent"]
        else:
            parallel_parent = order_service.find_parallel_card_parent(
                session,
                source_order_id=request.orderData.sourceOrderId,
                store_id=store_id,
            )
        if parallel_parent:
            if packtype_parallel is not None:
                base_source_order_id = packtype_parallel["base_id"]
                version = str(packtype_parallel["version"])
                shipping_no = packtype_parallel["shipping"]
            else:
                base_source_order_id, version, shipping_no = parallel_card_parts
            logger.info(
                "[submit_order] Parallel card order detected: sourceOrderId '%s' "
                "matches base card order %s ('%s', version %s, shipping %s) — skipping items/shipments validation",
                source_order_id,
                parallel_parent.order_id,
                parallel_parent.source_order_id,
                version,
                shipping_no,
            )
            # Version chain rule (LEGACY format only): submitting version N
            # (N >= 2) requires the previous version of the same base card
            # AND shipping number to already exist and be cancelled.
            # Otherwise the submission is rejected — a missing predecessor
            # will never be cancelled, and a still-active predecessor is
            # exactly the double-production this check exists to prevent.
            # New-rule cards skip this: their version number is the base's
            # sequential parallel-card count, not a rework of version N-1,
            # so an active predecessor is legitimate coexistence.
            if packtype_parallel is None and int(version) >= 2:
                prev_version = int(version) - 1
                # The version separator may be "-" or "_" — accept either form.
                prev_ids = {
                    f"{base_source_order_id}-{prev_version}_S{shipping_no}",
                    f"{base_source_order_id}_{prev_version}_S{shipping_no}",
                }
                prev_query = select(Order).where(
                    Order.source_order_id.in_(prev_ids),
                    Order.is_active.is_(True),
                )
                if store_id:
                    prev_query = prev_query.where(Order.store_id == store_id)
                prev = session.exec(prev_query).first()
                if not prev:
                    logger.warning(
                        "[submit_order] Parallel card '%s' rejected: previous version %s not submitted",
                        request.orderData.sourceOrderId, prev_version,
                    )
                    return _validation_failed([
                        {
                            "path": "orderData.sourceOrderId",
                            "message": (
                                f"Previous version of this parallel card order was not submitted: "
                                f"no active order found for version {prev_version} of base card "
                                f"'{base_source_order_id}' with shipping number '{shipping_no}'"
                            ),
                        }
                    ])
                if prev.status != OrderStatus.CANCELLED:
                    logger.warning(
                        "[submit_order] Parallel card '%s' rejected: previous version '%s' still active (status=%s)",
                        request.orderData.sourceOrderId, prev.source_order_id, prev.status.value,
                    )
                    return _validation_failed([
                        {
                            "path": "orderData.sourceOrderId",
                            "message": (
                                f"Previous version of this parallel card order is still being processed "
                                f"('{prev.source_order_id}', status '{prev.status.value}'); "
                                f"cancel it before submitting version {version}"
                            ),
                        }
                    ])
        elif parallel_card_parts:
            # The id looks like a parallel card but its base card does not exist
            # (in this store) — reject instead of creating an orphan that could
            # never resolve its parent for barcode/address inheritance.
            base_source_order_id, version, shipping_no = parallel_card_parts
            logger.warning(
                "[submit_order] Parallel card id '%s' has no base card order '%s' — rejecting",
                request.orderData.sourceOrderId,
                base_source_order_id,
            )
            return _validation_failed([
                {
                    "path": "orderData.sourceOrderId",
                    "message": (
                        f"Parallel card order references unknown base card order "
                        f"'{base_source_order_id}' (version {version}, shipping {shipping_no})"
                    ),
                }
            ])

        # Items validation (same rules as POST /order/validate). Parallel card
        # orders keep their documented items/shipments validation skip.
        if not parallel_parent:
            # SKU check: every item's sku must resolve to an active SKU in this
            # store via its source_sku pattern (exact or regex match) —
            # otherwise the order could never be pushed to QPMN later.
            sku_errors = []
            for idx, item in enumerate(request.orderData.items):
                if not item.sku:
                    sku_errors.append({
                        "path": f"orderData.items.{idx}.sku",
                        "message": "SKU is required for all items",
                    })
                    continue
                if not find_sku_by_ref(session, item.sku, active_only=True, store_id=store_id):
                    sku_errors.append({
                        "path": f"orderData.items.{idx}.sku",
                        "message": "Invalid or inactive SKU",
                    })
            if sku_errors:
                return _validation_failed(sku_errors)

            # File accessibility check: every component with fetch=true must
            # point at a reachable URL, otherwise the downstream design-file
            # download would fail.
            file_errors = [
                {
                    "path": f"orderData.items.{idx}.components.{cidx}.path",
                    "message": f"File not accessible: {component.path}",
                }
                for idx, item in enumerate(request.orderData.items)
                for cidx, component in enumerate(item.components or [])
                if component.fetch and component.path and not is_file_accessible(component.path)
            ]
            if file_errors:
                return _validation_failed(file_errors)

        # Create order via service (stored under the normalized main part)
        order = order_service.create_order(
            session,
            source_account=request.destination.name,
            source_order_id=source_order_id,
            destination=request.destination.model_dump(),
            order_data=request.orderData.model_dump(),
            store_id=store_id,
            order_type=OrderType.PARALLEL_CARD if parallel_parent else OrderType.BASE_CARD,
        )

        # Record the parallel-card link on the created order's logs. The
        # version/shipping are parsed from the STORED id — legacy-format
        # submissions and new-rule packType cards (whose submitted id has
        # no version segment) both resolve through it.
        if parallel_parent:
            _, version, shipping_no = parse_parallel_card_id(source_order_id)
            order_service.append_log(
                order, "parallel_card_detected",
                f"Parallel card (version {version}, shipping {shipping_no}) of "
                f"base card order {parallel_parent.order_id} "
                f"(sourceOrderId '{parallel_parent.source_order_id}'); ",
            )
            session.add(order)
            session.commit()
            session.refresh(order)

            # A parallel card arriving AFTER its base card was refunded:
            # the shipment decision is a human call — alert the
            # return_rework group (Topps Now confirmation + Cancel
            # Shipment button in the email) instead of auto-cancelling.
            # Non-blocking: the submission itself already succeeded.
            if parallel_parent.status == OrderStatus.REFUNDED:
                try:
                    enqueue_parallel_card_refund_email(session, order, parallel_parent)
                except Exception as alert_exc:
                    logger.error(
                        "[submit_order] Refund alert email failed for parallel "
                        "card %s of refunded base card %s: %s",
                        order.order_id, parallel_parent.order_id, alert_exc,
                    )

        # Upload order payload to OSS and get pre-signed URL
        oss_url = None
        try:
            oss_object_key = f"orders/{order.order_id}.json"
            oss_url = oss_service.upload_json_and_get_url(oss_object_key, request.model_dump(exclude_none=True))
        except Exception as oss_exc:
            logger.warning("[Orders] OSS upload failed for order %s: %s", order.order_id, oss_exc)

        # Build response (SiteFlow-compatible format)
        source_account_id = base64.b64encode(store_id.encode()).decode() if store_id else None
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

        resp = OrderSubmissionResponse(
            **{"_id": order.order_id},
            url=oss_url,
            timestamp=timestamp,
            sourceAccountId=source_account_id,
        )
        _log_response(_POST_ORDER_ENDPOINT, resp.model_dump())
        return resp

    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        logger.error("[Orders] Order submission failed: %s", e, exc_info=True)
        error_resp = OrderCreationErrorResponse(
            error={
                "ofError": True,
                "statusCode": 500,
                "message": f"Order submission failed: {str(e)}",
            }
        )
        return JSONResponse(
            status_code=500,
            content=error_resp.model_dump(),
        )


@router.get("/order", response_model=OrdersListResponse)
def get_all_orders(
    page: int = Query(1, ge=1, description="The page number to return"),
    pagesize: int = Query(10, ge=1, le=100, description="Number of orders per page"),
    session: Session = Depends(get_session),
    store_id: Optional[str] = Depends(get_client_store_id),
):
    """
    Get All Orders - Retrieves a paginated list of orders.

    Returns a paginated list of orders for the authenticated client's store.
    If using bootstrap credentials, returns all orders.
    """
    _log_request("GET /order", {"page": page, "pagesize": pagesize})
    try:
        orders, total_count, total_pages = order_service.get_all_orders(
            session,
            store_id=store_id,
            page=page,
            pagesize=pagesize,
        )

        order_summaries = [
            OrderSummary(
                id=order.order_id,
                destination=order.destination,
                source=order.source,
                orderData=_enrich_order_data_with_status(order.order_data, order.status),
            )
            for order in orders
        ]

        resp = OrdersListResponse(
            success=True,
            count=total_count,
            page=page,
            pages=total_pages,
            data=order_summaries,
        )
        _log_response("GET /order", resp.model_dump())
        return resp

    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to retrieve orders: {str(e)}",
        )


def _extract_tracking_info(session: Session, order: Order) -> List[Dict[str, Any]]:
    """Extract the latest tracking data for an order from inbound webhook logs.

    Searches ``webhook_logs`` for the most recent inbound QPMN shipment event
    (``package_shipped`` or ``order_item_*`` with shipments) and returns the
    tracking fields.

    Returns a list of dicts (one per shipment) with keys:
    ``trackingNumber``, ``trackingUrl``, ``company``, ``shipDate``.
    """
    tracking_list: List[Dict[str, Any]] = []
    logs = session.exec(
        select(WebhookLog)
        .where(
            (WebhookLog.order_id == order.order_id)
            & (WebhookLog.direction == WebhookDirection.INBOUND)
            & (WebhookLog.source == "QPMN")
        )
        .order_by(WebhookLog.created_at.desc())
    ).all()

    for log in logs:
        payload = log.payload or {}
        # package_shipped events have tracking fields at the top level
        shipments = payload.get("shipments") or []
        if shipments:
            for s in shipments:
                tracking_list.append({
                    "trackingNumber": s.get("trackingNumber"),
                    "trackingUrl": s.get("trackingUrl"),
                    "company": s.get("company"),
                    "shipDate": s.get("shipDate"),
                })
            break
        # order_item_* events with embedded shipments
        if "trackingNumber" in payload:
            tracking_list.append({
                "trackingNumber": payload.get("trackingNumber"),
                "trackingUrl": payload.get("trackingUrl"),
                "company": payload.get("company"),
                "shipDate": payload.get("shipDate"),
            })
            break

    return tracking_list


def _build_order_status_shipments(
    order: Order,
    tracking_list: List[Dict[str, Any]],
) -> Optional[List[OrderStatusShipment]]:
    """Build the top-level ``shipments`` array for the order status response.

    Merges carrier info from ``order.order_data["shipments"]`` with tracking
    data extracted from webhook logs.  When the order has no shipments
    defined in ``order_data`` but tracking data exists from webhook events,
    those tracking entries are used directly.
    """
    order_data = order.order_data or {}
    order_shipments = order_data.get("shipments") or []

    if not order_shipments and not tracking_list:
        return None

    def _parse_shipped_date(raw: Any) -> Optional[str]:
        """Convert epoch-ms or ISO string to ``YYYY-MM-DDTHH:MM:SS.mmmZ``."""
        if not raw:
            return None
        try:
            ts = int(raw)
            return datetime.fromtimestamp(ts / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        except (ValueError, TypeError):
            # Already an ISO-8601 string — return as-is
            return str(raw)

    def _carrier_from_tracking(tracking: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Build a minimal carrier dict from webhook ``company`` field."""
        company = tracking.get("company")
        if company:
            return {"code": company}
        return None

    result: List[OrderStatusShipment] = []

    if order_shipments:
        for idx, ship in enumerate(order_shipments):
            carrier = ship.get("carrier") if isinstance(ship, dict) else None
            tracking = tracking_list[idx] if idx < len(tracking_list) else {}

            # Webhook company overrides order_data carrier when present
            if not carrier:
                carrier = _carrier_from_tracking(tracking)

            result.append(OrderStatusShipment(
                carrier=carrier,
                shippedDate=_parse_shipped_date(tracking.get("shipDate")),
                trackingNumber=tracking.get("trackingNumber"),
                trackingUrl=tracking.get("trackingUrl"),
                status=order.status.value if idx == 0 else None,
                shipmentIndex=ship.get("shipmentIndex", idx) if isinstance(ship, dict) else idx,
            ))
    else:
        # No shipments in order_data — use tracking entries directly
        for idx, tracking in enumerate(tracking_list):
            result.append(OrderStatusShipment(
                carrier=_carrier_from_tracking(tracking),
                shippedDate=_parse_shipped_date(tracking.get("shipDate")),
                trackingNumber=tracking.get("trackingNumber"),
                trackingUrl=tracking.get("trackingUrl"),
                status=order.status.value if idx == 0 else None,
                shipmentIndex=idx,
            ))

    return result if result else None


@router.get(
    "/order/details/{order_id}",
    response_model=OrderStatusResponse,
    responses={
        404: {
            "description": "Order not found.",
            "content": {"application/json": {"example": {
                "success": False,
                "error": {
                    "ofError": True,
                    "statusCode": 404,
                    "code": 211,
                    "message": "Order not found",
                },
            }}},
        },
        500: {
            "description": "Internal server error.",
            "content": {"application/json": {"example": {
                "success": False,
                "error": {
                    "ofError": True,
                    "statusCode": 500,
                    "message": "Failed to retrieve order",
                },
            }}},
        },
    },
)
def get_order_status(
    order_id: str,
    includes: Optional[List[str]] = Query(None, alias="includes[]", description="Additional data to include (e.g., shipments)"),
    session: Session = Depends(get_session),
    store_id: Optional[str] = Depends(get_client_store_id),
):
    """
    Get Order Status - Retrieves order status in SiteFlow-compatible format.

    Returns order details with top-level ``shipments`` array containing carrier
    and tracking information.

    **Error responses** follow the SiteFlow format:
    ``{"success": false, "error": {"ofError": true, "statusCode": 404, "code": 211, "message": "Order not found"}}``
    """
    _log_request("GET /order/details/{order_id}", {"order_id": order_id, "includes": includes})
    try:
        order = order_service.get_order_by_id(session, order_id, store_id=store_id)

        if not order:
            error_resp = OrderCreationErrorResponse(
                error={
                    "ofError": True,
                    "statusCode": 404,
                    "code": 211,
                    "message": "Order not found",
                }
            )
            return JSONResponse(status_code=404, content=error_resp.model_dump())

        # Build order object with enriched status
        order_data = _enrich_order_data_with_status(order.order_data, order.status)
        # Parallel-card orders expose each item's QPMN supplierStockNo
        # (order barcode + zero padding + item index, fixed 15 digits) as orderData.items[].barcode.
        if order.type == OrderType.PARALLEL_CARD:
            order_data = _with_parallel_card_barcodes(order_data, order.barcode)
        full_order = FullOrder(
            id=order.order_id,
            destination=order.destination,
            source=_clean_source(order.source),
            orderData=order_data,
            version=order.version,
        )

        # Build shipments array when includes[]=shipments is requested
        shipments: List[OrderStatusShipment] = []
        if includes and "shipments" in includes:
            tracking_list = _extract_tracking_info(session, order)
            shipments = _build_order_status_shipments(order, tracking_list) or []

        resp = OrderStatusResponse(
            order=_strip_none(full_order.model_dump(by_alias=True)),
            orderId=order.order_id,
            shipments=shipments,
        )
        _log_response("GET /order/details/{order_id}", resp.model_dump())
        return resp

    except Exception as e:
        logger.error("[Orders] Failed to get order status: %s", e, exc_info=True)
        error_resp = OrderCreationErrorResponse(
            error={
                "ofError": True,
                "statusCode": 500,
                "message": f"Failed to retrieve order: {str(e)}",
            }
        )
        return JSONResponse(status_code=500, content=error_resp.model_dump())


@router.put(
    "/order/{order_id}",
    response_model=OrderUpdateResponse,
)
def update_order(
    order_id: str,
    request: OrderUpdateRequest,
    session: Session = Depends(get_session),
    store_id: Optional[str] = Depends(get_client_store_id),
):
    """
    Update an Order - Updates an existing order's address or content.

    **Address update** (when ``orderData.shipments`` has items):
    Checks that the order status allows updates, then fetches the latest
    delivery address from OMS and pushes it to QPMN via the update-address
    API.

    **Content update** (when ``orderData.shipments`` is empty or absent):
    Treats this as a content/artwork change. The current order is cancelled
    first via QPMN; if the order cannot be cancelled (e.g. ``printready`` /
    ``printed`` / ``shipped`` / ``cancelled``), the update is rejected with
    HTTP **409**. On success, a new order is created with the same
    ``sourceOrderId`` but a different platform order id — the response's
    ``order`` is the new order, and ``cancelledOrderId`` is the old one's id.
    The recreated order's version increments, so its QPMN-facing order
    number becomes ``{sourceOrderId}-v{N}`` (QPMN keeps that number unique
    even for cancelled orders).
    Requires both ``destination`` and ``orderData`` in the request body.
    """
    _log_request("PUT /order/{order_id}", {"order_id": order_id, **request.model_dump()})
    try:
        order = order_service.get_order_by_id(session, order_id, store_id=store_id)

        if not order:
            detail = (
                f"Order with order_id '{order_id}' not found"
                + (" or access denied" if store_id else "")
            )
            raise HTTPException(status_code=404, detail=detail)

        # --- Determine request type ---
        has_shipments = (
            request.orderData is not None
            and request.orderData.shipments
            and len(request.orderData.shipments) > 0
        )

        if has_shipments:
            # === Address update path ===
            # 1. Check order status is updatable
            if order.status not in UPDATABLE_STATUSES:
                order_service.append_log(
                    order, "address_update_rejected",
                    f"Cannot update order with status '{order.status.value}'.",
                )
                session.add(order)
                session.commit()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot update order with status '{order.status.value}'."
                    ),
                )

            # 2. Update order_data in DB (persist new shipments, but don't
            #    bump version yet). A parallel-card address update echoes
            #    the base order's payload — replacing order_data wholesale
            #    would clobber this card's own items (e.g. its PARALLEL sku
            #    replaced by the base's). Only the shipments (the address
            #    baseline the sync compares against) are taken from the
            #    body; everything else keeps the stored order_data.
            if request.orderData is not None:
                if order.type == OrderType.PARALLEL_CARD:
                    new_data = dict(order.order_data or {})
                    new_data["shipments"] = request.orderData.model_dump().get("shipments")
                    order.order_data = new_data
                else:
                    order.order_data = request.orderData.model_dump()
            if request.destination is not None:
                order.destination = request.destination.model_dump()
            session.add(order)
            session.commit()
            session.refresh(order)

            # 3. Fetch address from OMS and update QPMN
            try:
                address_result = order_service.sync_order_address(session, order)
            except Exception as addr_exc:
                logger.warning("[Orders] Address sync failed for order %s: %s", order.order_id, addr_exc)
                address_result = {"address_changed": False, "qpmn_updated": None, "error": str(addr_exc)}

            full_order = FullOrder(
                id=order.order_id,
                destination=order.destination,
                source=order.source,
                orderData=order.order_data,
                version=order.version,
            )

            # Build response message and record the outcome in order logs
            if address_result.get("address_changed"):
                qpmn_updated = address_result.get("qpmn_updated")
                if qpmn_updated:
                    msg = "Address updated in QPMN successfully."
                    action = "address_update_succeeded"
                    # Bump version only on success
                    order.version += 1
                elif qpmn_updated is False:
                    # Failure log already written by sync_order_address
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail="Address changed but QPMN update failed.",
                    )
                else:
                    msg = "Address changed but no store_order_id (skipped QPMN)."
                    action = "address_update_skipped"
                    # Bump version (address changed locally even if QPMN was skipped)
                    order.version += 1
            elif address_result.get("error"):
                msg = f"Address sync failed: {address_result['error']}"
                action = "address_update_failed"
            else:
                msg = "Address unchanged."
                action = "address_update_unchanged"

            order_service.append_log(order, action, msg)
            session.add(order)
            session.commit()
            session.refresh(order)
            full_order.version = order.version

            resp = OrderUpdateResponse(
                success=True,
                message=msg,
                order=full_order,
            )
            _log_response("PUT /order/{order_id}", resp.model_dump())
            return resp

        else:
            # === Content update path ===
            # Recreating the order requires full destination/orderData — can't
            # cancel the original on a partial payload we then can't rebuild from.
            if request.destination is None or request.orderData is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Content update requires both 'destination' and 'orderData' to recreate the order.",
                )

            old_order_id = order.order_id
            old_source_order_id = order.source_order_id
            old_version = order.version or 1

            # Cancel current order first; if it can't be cancelled, it can't be updated.
            try:
                order = order_service.cancel_order(session, order)
            except OrderNotCancellableError:
                order_service.append_log(
                    order, "content_update_rejected",
                    f"Cannot update order content: order status "
                    f"'{order.status.value}' does not allow cancellation.",
                )
                session.add(order)
                session.commit()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot update order content: order status "
                        f"'{order.status.value}' does not allow cancellation, "
                        f"which is required for content updates."
                    ),
                )
            except QPMNCancelError as qpmn_err:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Cannot cancel order for content update: {str(qpmn_err)}",
                )

            # Re-create the order with the new content, same source_order_id,
            # different platform order id — mirrors the previous standalone
            # artwork-update endpoint's contract. The version increments so
            # the QPMN-facing externalOrderNumber becomes
            # "{sourceOrderId}-v{N}" (QPMN keeps it unique even for
            # cancelled orders).
            order_data = request.orderData.model_dump()
            order_data["sourceOrderId"] = old_source_order_id

            new_order = order_service.create_order(
                session,
                source_account=request.destination.name,
                source_order_id=old_source_order_id,
                destination=request.destination.model_dump(),
                order_data=order_data,
                store_id=store_id,
                # Content updates recreate the same order — keep its type
                order_type=order.type,
                version=old_version + 1,
            )

            full_order = FullOrder(
                id=new_order.order_id,
                destination=new_order.destination,
                source=new_order.source,
                orderData=new_order.order_data,
                version=new_order.version,
            )

            resp = OrderUpdateResponse(
                success=True,
                message="Order content updated: original order cancelled and a new order created.",
                order=full_order,
                cancelledOrderId=old_order_id,
            )
            _log_response("PUT /order/{order_id}", resp.model_dump())
            return resp

    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        logger.error("[Orders] Order update failed: %s", str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Order update failed: {str(e)}",
        )


def _siteflow_error(message: str, name: str, code: int) -> HTTPException:
    """Build a SiteFlow-compatible HTTPException.

    SiteFlow error response format:
        {"success": false, "error": {"message": "...", "name": "...", "code": 404}}
    """
    error_resp = SiteFlowErrorResponse(
        success=False,
        error={"message": message, "name": name, "code": code},
    )
    return HTTPException(status_code=code, detail=error_resp.model_dump())


@router.put("/order/{source_account}/{source_order_id}/cancel", response_model=VfsOrderCancelByIdResponse)
def cancel_order(
    source_account: str,
    source_order_id: str,
    session: Session = Depends(get_session),
    store_id: Optional[str] = Depends(get_client_store_id),
):
    """
    Cancel Order - Cancels an existing order using the source account and source order ID.

    Attempts to cancel an order that hasn't been completed or shipped.
    Only allows cancellation of orders belonging to the authenticated client's store.

    Success responds with the same SiteFlow-style cancel body as
    ``PUT /api/order/{order_id}/cancel`` (destination + orderData objects):

    ```json
    {
        "destination": {"name": "qp", "id": "<order_id>"},
        "orderData": {"sourceOrderId": "UK-1273003-S_S1222704", "status": "cancelled"}
    }
    ```

    **sourceOrderId resolution** (see ``_find_order_for_vfs_cancel``): the id
    is matched exactly first (legacy rows store the full
    ``<OMS no>_S<shipment>`` id); when nothing matches, the main part
    (suffix stripped) is tried and the found order must carry the submitted
    id in ``order_data.sourceOrderId`` — a mismatch (different shipment,
    e.g. after a design change) is reported as not found.

    Error responses use the SAME ofError envelope as
    ``PUT /api/order/{order_id}/cancel`` (same shape as the order-creation
    errors), code 215 for a status that no longer allows cancellation:

    ```json
    {"success": false, "error": {"ofError": true, "statusCode": 400,
     "code": 215, "message": "Order already cancelled or shipped"}}
    ```

    | HTTP Code | code | Scenario                                       |
    |-----------|------|-------------------------------------------------|
    | 400       | 215  | Order already cancelled or shipped              |
    | 404       | 404  | Order not found or access denied                |
    | 502       | 502  | QPMN cancel API call failed                     |
    | 500       | 500  | Unexpected internal error                       |
    """
    _log_request("PUT /order/cancel", {"source_account": source_account, "source_order_id": source_order_id})
    try:
        # Two-step target resolution: exact id first, then the main part
        # (current orders are stored under the OMS order number) with an
        # order_data.sourceOrderId consistency check — see
        # _find_order_for_vfs_cancel.
        order = _find_order_for_vfs_cancel(session, source_account, source_order_id, store_id)

        if not order:
            return _vfs_cancel_error(
                404, 404,
                f"Order with sourceOrderId '{source_order_id}' not found"
                + (" or access denied" if store_id else ""),
                endpoint="PUT /order/cancel",
            )

        # Timeline entry identifying the cancellation initiator — mirrors the
        # OMS cancel endpoint's "oms_cancel_requested" entry, so a VFS-originated
        # cancellation is distinguishable from the generic "Order status updated
        # to cancelled" entry. cancel_order commits it together with the
        # outcome on every path (success, not-cancellable, QPMN failure).
        order_service.append_log(
            order, "vfs_cancel_requested",
            "VFS requested cancellation",
        )

        try:
            order = order_service.cancel_order(session, order, initiated_by="vfs")
        except OrderNotCancellableError:
            return _vfs_cancel_error(
                400, 215, "Order already cancelled or shipped",
                endpoint="PUT /order/cancel",
            )
        except QPMNCancelError as qpmn_err:
            return _vfs_cancel_error(
                502, 502, str(qpmn_err),
                endpoint="PUT /order/cancel",
            )

        # Once QPMN confirms the BASE card's cancellation, cascade to its
        # not-yet-shipped parallel cards — same rules as the OMS cancel
        # endpoint and the return flow (non-blocking; no VFS/OMS postback
        # for the cards, return_rework email only).
        if order.type == OrderType.BASE_CARD:
            try:
                order_service.cancel_parallel_cards_of_base(session, order, trigger="cancel")
            except Exception as e:
                logger.error(
                    "[Orders] Parallel card cancel failed after base card "
                    "cancel %s: %s",
                    order.order_id, e,
                )

        resp = _vfs_cancel_success_response(order)
        _log_response("PUT /order/cancel", resp.model_dump())
        return resp

    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        return _vfs_cancel_error(
            500, 500, f"Order cancellation failed: {str(e)}",
            endpoint="PUT /order/cancel",
        )


def _vfs_cancel_success_response(order: Order) -> VfsOrderCancelByIdResponse:
    """The SiteFlow-style cancel success body shared by BOTH VFS cancel
    endpoints (by order id and by source account + source order id):
    destination.id = the internal order_id, orderData.sourceOrderId echoes
    VFS's ORIGINAL submitted id (order_data.sourceOrderId, with its
    ``_S<shipment>`` tail), orderData.status = the resulting status."""
    destination_name = (
        (order.destination or {}).get("name") or order.source_account
    )
    source_order_id = (
        (order.order_data or {}).get("sourceOrderId") or order.source_order_id
    )
    return VfsOrderCancelByIdResponse(
        destination={"name": destination_name, "id": order.order_id},
        orderData={"sourceOrderId": source_order_id, "status": "cancelled"},
    )


def _vfs_cancel_error(
    status_code: int, code: int, message: str, endpoint: str = "PUT /order/cancel-by-id"
) -> JSONResponse:
    """Build the VFS cancel error response (BOTH endpoints) — the ofError
    envelope (same shape as the order-creation errors), with the VFS
    cancel-specific code 215 for a status that no longer allows
    cancellation."""
    error_resp = OrderCreationErrorResponse(
        error={
            "ofError": True,
            "statusCode": status_code,
            "code": code,
            "message": message,
        }
    )
    _log_response(endpoint, error_resp.model_dump())
    return JSONResponse(status_code=status_code, content=error_resp.model_dump())


@router.put("/order/{order_id}/cancel", response_model=VfsOrderCancelByIdResponse)
def cancel_order_by_id(
    order_id: str,
    session: Session = Depends(get_session),
    store_id: Optional[str] = Depends(get_client_store_id),
):
    """
    Cancel Order by ID (VFS) - cancels an existing order using the gateway's
    internal order id (the ``_id`` returned by POST /order).

    Success responds with the SiteFlow-style cancel body — the creation
    response's destination/orderData objects with the cancellation outcome:

    ```json
    {
        "destination": {"name": "qp", "id": "<order_id>"},
        "orderData": {"sourceOrderId": "UK-1273003-S_S1222704", "status": "cancelled"}
    }
    ```

    ``destination.id`` is the internal order_id; ``orderData.sourceOrderId``
    echoes VFS's ORIGINAL submitted id (with its ``_S<shipment>`` tail);
    ``orderData.status`` is the resulting status.

    Failures use the ofError envelope (same shape as the order-creation
    errors), code 215 for a status that no longer allows cancellation:

    ```json
    {"success": false, "error": {"ofError": true, "statusCode": 400,
     "code": 215, "message": "Order already cancelled or shipped"}}
    ```

    | HTTP Code | code | Scenario                                              |
    |-----------|------|-------------------------------------------------------|
    | 400       | 215  | Order already cancelled or shipped (non-cancellable)  |
    | 404       | 404  | Order not found or access denied (store scope)        |
    | 502       | 502  | QPMN cancel API call failed                           |
    | 500       | 500  | Unexpected internal error                              |

    Cancellation behaviour mirrors the source-account endpoint: QPMN
    order-cancel/shipment-cancel per status, VFS-only notifications
    (initiated_by="vfs"), and a confirmed BASE-card cancel cascades to its
    active parallel cards.
    """
    _log_request("PUT /order/cancel-by-id", {"order_id": order_id})
    try:
        order = order_service.get_order_by_id(session, order_id, store_id=store_id)
        if not order:
            return _vfs_cancel_error(
                404, 404,
                f"Order with id '{order_id}' not found"
                + (" or access denied" if store_id else ""),
            )

        # Timeline entry identifying the cancellation initiator (same entry
        # as the source-account cancel endpoint).
        order_service.append_log(
            order, "vfs_cancel_requested",
            "VFS requested cancellation by order id",
        )

        try:
            order = order_service.cancel_order(session, order, initiated_by="vfs")
        except OrderNotCancellableError:
            return _vfs_cancel_error(
                400, 215, "Order already cancelled or shipped",
            )
        except QPMNCancelError as qpmn_err:
            return _vfs_cancel_error(502, 502, str(qpmn_err))

        # A confirmed BASE-card cancel cascades to its active parallel
        # cards (non-blocking; return_rework email only).
        if order.type == OrderType.BASE_CARD:
            try:
                order_service.cancel_parallel_cards_of_base(session, order, trigger="cancel")
            except Exception as e:
                logger.error(
                    "[Orders] Parallel card cancel failed after base card "
                    "cancel %s: %s",
                    order.order_id, e,
                )

        resp = _vfs_cancel_success_response(order)
        _log_response("PUT /order/cancel-by-id", resp.model_dump())
        return resp

    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        return _vfs_cancel_error(500, 500, f"Order cancellation failed: {str(e)}")


# ---------------------------------------------------------------------------
# Platform JWT router – requires JWT Bearer token (for frontend platform)
# ---------------------------------------------------------------------------

jwt_router = APIRouter(
    prefix="/api/platform",
    tags=["Platform"],
)


@jwt_router.get("/orders", response_model=PlatformOrdersListResponse)
def platform_get_orders(
    page: int = Query(1, ge=1, description="The page number to return"),
    pagesize: int = Query(10, ge=1, le=100, description="Number of orders per page"),
    status_filter: Optional[List[OrderStatus]] = Query(None, alias="status[]", description="Filter by order status (supports multiple values, e.g. status[]=failed&status[]=errored)"),
    store_id: Optional[str] = Query(None, description="Filter by store ID"),
    storeId_alias: Optional[str] = Query(None, alias="storeId", include_in_schema=False, description="(alias of store_id)"),
    source_order_id: Optional[str] = Query(None, alias="sourceOrderId", description="Fuzzy search by source order ID"),
    sourceOrderIdContains_alias: Optional[str] = Query(None, alias="sourceOrderId__contains", include_in_schema=False, description="(alias of sourceOrderId, fuzzy search)"),
    store_order_id: Optional[str] = Query(None, alias="storeOrderId", description="Fuzzy search by store order ID (QPMN store order id)"),
    storeOrderIdContains_alias: Optional[str] = Query(None, alias="storeOrderId__contains", include_in_schema=False, description="(alias of storeOrderId, fuzzy search)"),
    partner_order_id: Optional[str] = Query(None, alias="partnerOrderId", description="Fuzzy search by partner order ID (QPMN logisticsInfo.orderNumber)"),
    partnerOrderIdContains_alias: Optional[str] = Query(None, alias="partnerOrderId__contains", include_in_schema=False, description="(alias of partnerOrderId, fuzzy search)"),
    created_at_gte: Optional[datetime] = Query(None, alias="createdAt__gte", description="Created-at lower bound (inclusive, ISO 8601 datetime or date)"),
    created_at_lte: Optional[datetime] = Query(None, alias="createdAt__lte", description="Created-at upper bound (inclusive, ISO 8601 datetime or date)"),
    sort_by: Optional[str] = Query(None, description="Sort column: createdAt, updatedAt, sourceOrderId, status (default: createdAt)"),
    sortBy_alias: Optional[str] = Query(None, alias="sortBy", include_in_schema=False, description="(alias of sort_by)"),
    sort_order: Optional[str] = Query(None, description="Sort direction: asc or desc (default: desc)"),
    sortOrder_alias: Optional[str] = Query(None, alias="sortOrder", include_in_schema=False, description="(alias of sort_order)"),
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Get Orders (JWT) - Retrieves a paginated list of orders.

    Requires JWT Bearer token. Admin/Editor/Viewer all have access.
    If user has a store_id, only returns orders for that store.
    Admin users can optionally filter by store_id query parameter.
    Supports filtering by multiple statuses: ?status[]=failed&status[]=errored
    Supports fuzzy search on sourceOrderId: ?sourceOrderId=ORD-12
    Supports fuzzy search on storeOrderId: ?storeOrderId=634087147
    Supports fuzzy search on partnerOrderId: ?partnerOrderId=602611250029
    Supports created-at range: ?createdAt__gte=2026-10-01&createdAt__lte=2026-10-31
    Supports sorting: ?sortBy=createdAt&sortOrder=desc
    Returns additional fields: sourceOrderId, logs, files, version, storeId.
    """
    # Outside the try block so the 403 for out-of-scope stores is not
    # swallowed into a 500 by the generic exception handler below.
    # ADMIN is unrestricted (optional store_id filter honored as-is);
    # EDITOR/VIEWER are always scoped to their own store and cannot
    # fall back to seeing other stores' data.
    effective_store_id = resolve_scoped_store_id(current_user, store_id or storeId_alias)
    try:
        # Dual-named sort params — accept both snake_case (sort_by) and
        # camelCase (sortBy). Whichever the caller supplies wins; when both
        # are present the snake_case form takes precedence.
        effective_sort_by = sort_by or sortBy_alias
        effective_sort_order = sort_order or sortOrder_alias or "desc"
        # Dual-named fuzzy-search param — accept both sourceOrderId and
        # sourceOrderId__contains (same LIKE %text% semantics; snake_case
        # form wins when both are supplied).
        effective_source_order_id = source_order_id or sourceOrderIdContains_alias
        # Same dual-naming for the store order id search.
        effective_store_order_id = store_order_id or storeOrderIdContains_alias
        effective_partner_order_id = partner_order_id or partnerOrderIdContains_alias
        orders, total_count, total_pages = order_service.get_all_orders(
            session,
            store_id=effective_store_id,
            page=page,
            pagesize=pagesize,
            statuses=status_filter,
            source_order_id=effective_source_order_id,
            store_order_id=effective_store_order_id,
            partner_order_id=effective_partner_order_id,
            created_at_gte=created_at_gte,
            created_at_lte=created_at_lte,
            sort_by=effective_sort_by,
            sort_order=effective_sort_order,
        )

        order_summaries = []
        for order in orders:
            parent_order_id, parent_source_order_id, parent_store_order_id = _parallel_parent_refs(session, order)
            order_summaries.append(PlatformOrderSummary(
                id=order.order_id,
                sourceOrderId=order.source_order_id,
                destination=order.destination,
                source=order.source,
                orderData=order.order_data,
                status=order.status.value,
                logs=order.logs,
                files=order.files,
                version=order.version,
                storeId=order.store_id,
                storeOrderId=order.store_order_id,
                partnerOrderId=order.partner_order_id,
                type=order.type.value,
                coolingOffSeconds=order.cooling_off_seconds,
                creationPayload=order.creation_payload,
                refund=order.refund,
                parentSourceOrderId=parent_source_order_id,
                parentOrderId=parent_order_id,
                parentStoreOrderId=parent_store_order_id,
                createdAt=order.created_at.isoformat() if order.created_at else None,
                updatedAt=order.updated_at.isoformat() if order.updated_at else None,
            ))

        return PlatformOrdersListResponse(
            success=True,
            count=total_count,
            page=page,
            pages=total_pages,
            data=order_summaries,
        )

    except Exception as e:
        logger.error(f"[API] Get order list failed:{str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to retrieve orders: {str(e)}",
        )


@jwt_router.get("/orders/{order_id}", response_model=PlatformOrderDetailsResponse)
def platform_get_order(
    order_id: str,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Get Order (JWT) - Retrieves detailed information for a specific order.

    Requires JWT Bearer token. EDITOR/VIEWER users only see orders for
    their own store; ADMIN is unrestricted.
    Returns additional fields: sourceOrderId, logs, files, version, storeId.
    """
    try:
        scoped_store_id = resolve_scoped_store_id(current_user)
        order = order_service.get_order_by_id(session, order_id, store_id=scoped_store_id)

        if not order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Order with ID '{order_id}' not found",
            )

        # Fetch the latest delivery and billing address records for this order
        delivery_address = session.exec(
            select(AddressModel)
            .where(
                (AddressModel.order_id == order.order_id)
                & (AddressModel.type == AddressType.DELIVERY)
            )
            .order_by(AddressModel.created_at.desc())  # type: ignore[union-attr]
        ).first()
        billing_address = session.exec(
            select(AddressModel)
            .where(
                (AddressModel.order_id == order.order_id)
                & (AddressModel.type == AddressType.BILLING)
            )
            .order_by(AddressModel.created_at.desc())  # type: ignore[union-attr]
        ).first()
        masked_delivery = _build_masked_address(delivery_address) if delivery_address else None
        masked_billing = _build_masked_address(billing_address) if billing_address else None

        # Fetch webhook logs for this order, sorted by created_at ascending
        webhook_logs = session.exec(
            select(WebhookLog)
            .where(WebhookLog.order_id == order.order_id)
            .order_by(WebhookLog.created_at.asc())  # type: ignore[union-attr]
        ).all()
        webhooks = [
            {
                "id": log.id,
                "direction": log.direction.value,
                "source": log.source,
                "eventStatus": log.event_status,
                "processStatus": log.process_status.value,
                "eventId": log.event_id,
                "storeOrderId": log.store_order_id,
                "storeOrderItemId": log.store_order_item_id,
                "payload": log.payload,
                "details": log.details,
                "retryCount": log.retry_count,
                "createdAt": log.created_at.isoformat() if log.created_at else None,
            }
            for log in webhook_logs
        ] if webhook_logs else None

        parent_order_id, parent_source_order_id, parent_store_order_id = _parallel_parent_refs(session, order)

        # Shipment tracking records — order_shipments is written by QPMN's
        # package_shipped webhook, so this is empty until the order ships.
        shipment_rows = session.exec(
            select(OrderShipment)
            .where(OrderShipment.order_id == order.order_id)
            .order_by(OrderShipment.created_at.asc())  # type: ignore[union-attr]
        ).all()
        shipments = [
            PlatformShipment(
                id=s.id,
                qpmnShipmentId=s.qpmn_shipment_id,
                shipmentIndex=s.shipment_index,
                trackingNumber=s.tracking_number,
                trackingUrl=s.tracking_url,
                carrier=s.carrier,
                shipDate=s.ship_date.isoformat() if s.ship_date else None,
                items=s.items,
            )
            for s in shipment_rows
        ] if shipment_rows else []

        # Parallel-card orders: derive shipment info from the order number
        # itself — the shipping number is the "_S" suffix of the parallel
        # card id ({base}_{version}_S{shippingNo}).
        parallelCardShipment = None
        if order.type == OrderType.PARALLEL_CARD:
            parsed = parse_parallel_card_id(order.source_order_id)
            if parsed:
                shipping_no = parsed[2]
                parallelCardShipment = ParallelCardShipment(
                    trackingNumber=shipping_no,
                    trackingUrl=f"{settings.TRACKING_URL_PREFIX}{quote(shipping_no)}",
                )

        full_order = PlatformFullOrder(
            id=order.order_id,
            sourceOrderId=order.source_order_id,
            destination=order.destination,
            source=order.source,
            orderData=order.order_data,
            status=order.status.value,
            logs=order.logs,
            files=order.files,
            version=order.version,
            storeId=order.store_id,
            storeOrderId=order.store_order_id,
            partnerOrderId=order.partner_order_id,
            type=order.type.value,
            coolingOffSeconds=order.cooling_off_seconds,
            creationPayload=order.creation_payload,
            refund=order.refund,
            parentSourceOrderId=parent_source_order_id,
            parentOrderId=parent_order_id,
            parentStoreOrderId=parent_store_order_id,
            parentRefund=_parallel_parent_refund(session, order),
            createdAt=order.created_at.isoformat() if order.created_at else None,
            updatedAt=order.updated_at.isoformat() if order.updated_at else None,
            deliveryAddress=masked_delivery,
            billingAddress=masked_billing,
            webhooks=webhooks,
            shipments=shipments,
            parallelCardShipment=parallelCardShipment,
        )

        return PlatformOrderDetailsResponse(success=True, order=full_order)

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to retrieve order: {str(e)}",
        )


@jwt_router.post("/orders/{order_id}/republish", response_model=PlatformOrderRepublishResponse)
def platform_republish_order(
    order_id: str,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_editor_or_above),
):
    """
    Republish Order (JWT) - Reset an order and re-enqueue it for publishing.

    Requires JWT Bearer token with editor or admin role. EDITOR users can
    only republish orders belonging to their own store; ADMIN is unrestricted.

    An order may only be republished when:
    - its status is ``received`` or ``failed``, and
    - it has no ``storeOrderId`` yet (never successfully accepted by QPMN), and
    - no other order in the same store shares its ``sourceOrderId``
      (cancelled/errored siblings don't count — they free the id, same
      rule as submission-time duplicate checking) — otherwise the
      republish would create a duplicate push on the QPMN side.

    When both conditions hold, the order status is reset to ``received`` and
    a new publish task is enqueued to the ``order_publishing`` queue, which
    re-runs the whole pipeline (received -> pending -> validated -> ...).
    """
    # Outside the try block so the 403 for out-of-scope stores is not
    # swallowed into a 500 by the generic exception handler below.
    scoped_store_id = resolve_scoped_store_id(current_user)
    try:
        order = order_service.get_order_by_id(session, order_id, store_id=scoped_store_id)
        if not order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Order with ID '{order_id}' not found",
            )

        # Condition 1: only received/failed orders may be republished —
        # anything else is already in flight or needs a different remedy.
        if order.status not in REPUBLISHABLE_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Order with ID '{order_id}' has status '{order.status.value}' and "
                    "cannot be republished; only received or failed orders can be republished"
                ),
            )

        # Condition 2: only orders that were never accepted by QPMN (no
        # store_order_id assigned yet) may be republished.
        if order.store_order_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Order with ID '{order_id}' has already been accepted by QPMN "
                    f"(storeOrderId='{order.store_order_id}') and cannot be republished"
                ),
            )

        # Condition 3: no other order in the same store may share this
        # source_order_id. SQL ``NULL = NULL`` never matches, so orders
        # without a store are compared through ``IS NULL`` instead.
        # CANCELLED / ERRORED siblings are excluded — they free the
        # source_order_id for reuse, exactly like the submission-time
        # check_duplicate (the artwork-update flow cancels an order and
        # immediately re-creates one with the same id). Soft-deleted orders
        # (is_active=false) are ignored for the same reason.
        duplicate_query = select(Order).where(
            Order.source_order_id == order.source_order_id,
            Order.order_id != order.order_id,
            Order.status.not_in([OrderStatus.CANCELLED, OrderStatus.ERRORED]),
            Order.is_active.is_(True),
        )
        if order.store_id:
            duplicate_query = duplicate_query.where(Order.store_id == order.store_id)
        else:
            duplicate_query = duplicate_query.where(Order.store_id.is_(None))  # type: ignore[union-attr]
        duplicate = session.exec(duplicate_query).first()
        if duplicate:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Another order with sourceOrderId '{order.source_order_id}' already "
                    f"exists in the same store (order_id='{duplicate.order_id}'); "
                    "republish is not allowed"
                ),
            )

        # Reset the status back to received; publish_order() validates the
        # received -> pending transition itself before re-running.
        republish_msg = (
            f"Republish requested via platform API by user "
            f"'{current_user.username}'; status reset to received"
        )
        from_status, level = record_status_change(
            order, OrderStatus.RECEIVED, "order_republish_requested", republish_msg,
            worker="platform_api",
        )
        session.add(order)
        session.commit()
        session.refresh(order)
        enqueue_status_change_email(session, order, from_status, OrderStatus.RECEIVED, level, republish_msg)

        # Enqueue the publish task with the same payload shape as create_order()
        task_payload = {
            "order_id": order.order_id,
            "source_order_id": order.source_order_id,
            "status": order.status.value,
            "created_at": order.created_at.isoformat() if order.created_at else None,
        }
        publish_order.apply_async(args=[task_payload])

        return PlatformOrderRepublishResponse(
            success=True,
            message=f"Order '{order_id}' reset to received and queued for publishing",
            orderId=order.order_id,
            status=order.status.value,
        )

    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        logger.error(f"[API] Republish order failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to republish order: {str(e)}",
        )


@jwt_router.post("/orders/{order_id}/reorder", response_model=PlatformOrderReorderResponse)
def platform_reorder_order(
    order_id: str,
    request: PlatformOrderReorderRequest,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_editor_or_above),
):
    """
    Reorder Order (JWT) — create a rework of an order.

    Requires JWT Bearer token with editor or admin role. EDITOR users can
    only reorder orders belonging to their own store; ADMIN is unrestricted.

    A rework is a NEW production order (type ``rework``) derived from the
    parent order identified by *order_id*:

    - **sourceOrderId**: ``RE-{sequence}-{root sourceOrderId}`` where the
      root is the parent base order's id and the sequence counts that
      order's existing reworks (any status, never reused), e.g. the first
      rework of ``X`` → ``RE-1-X``, a second rework of ``X`` →
      ``RE-2-X``.
    - **Items**: ``items`` omitted or empty = full rework (every parent
      item at its original quantity). Otherwise each selector identifies
      one parent item by ``sourceItemId`` (preferred) or 0-based
      ``itemIndex`` — exactly one — with a ``quantity`` between 1 and the
      parent item's quantity.
    - **Shipping address**: defaults to the parent order's stored address;
      an optional ``shipTo`` object replaces the delivery address
      (address1/town/postcode/isoCountry required).
    - **Design files**: reused from the parent's QPMN file-library uploads
      (the original OSS component URLs have expired) — the parent's own
      data is never modified.
    - **Notifications**: the rework enters the normal publish → validate
      → push pipeline, but NONE of its status changes are ever notified
      to VFS or OMS (internal email notifications still fire).

    Allowed parent statuses: produced, shipped, returning,
    returncompleted. Only base_card orders can be reworked — parallel-card
    and rework orders cannot (a redo of a redo is not supported).
    """
    # Outside the try block so the 403 for out-of-scope stores is not
    # swallowed into a 500 by the generic exception handler below.
    scoped_store_id = resolve_scoped_store_id(current_user)
    try:
        parent = order_service.get_order_by_id(session, order_id, store_id=scoped_store_id)
        if not parent:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Order with ID '{order_id}' not found",
            )

        if parent.type == OrderType.PARALLEL_CARD:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Order with ID '{order_id}' is a parallel-card order and cannot "
                    "be reworked; parallel cards are re-submitted via their own "
                    "version-chain flow"
                ),
            )

        if parent.type == OrderType.REWORK:
            rework_meta = (
                (parent.order_data or {}).get("rework")
                or (parent.order_data or {}).get("reorder")
                or {}
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Order with ID '{order_id}' is itself a rework and cannot be "
                    "reworked; place a new rework on the original base order "
                    f"('{rework_meta.get('root') or 'unknown'}')"
                ),
            )

        if parent.status not in REORDERABLE_PARENT_STATUSES:
            allowed = ", ".join(sorted(s.value for s in REORDERABLE_PARENT_STATUSES))
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Order with ID '{order_id}' has status '{parent.status.value}' and "
                    f"cannot be reworked; only {allowed} orders can be reworked"
                ),
            )

        order = order_service.create_reorder_order(
            session,
            parent=parent,
            selectors=[selector.model_dump() for selector in request.items] if request.items else None,
            ship_to=request.shipTo.model_dump() if request.shipTo else None,
            created_by=current_user.username,
        )

        return PlatformOrderReorderResponse(
            success=True,
            message=(
                f"Rework '{order.source_order_id}' of order '{parent.source_order_id}' "
                "created and queued for publishing"
            ),
            orderId=order.order_id,
            sourceOrderId=order.source_order_id,
            parentSourceOrderId=parent.source_order_id,
            status=order.status.value,
            type=order.type.value,
        )

    except ReorderValidationError as e:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Reorder validation failed: {str(e)}",
        )
    except ReorderConflictError as e:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        )
    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        logger.error(f"[API] Reorder order failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create rework order: {str(e)}",
        )


@jwt_router.post("/orders/{order_id}/query", response_model=PlatformOrderQueryResponse)
def platform_query_order(
    order_id: str,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_editor_or_above),
):
    """
    Query QPMN Order (JWT) — fetch the live order details from QPMN.

    Requires JWT Bearer token with editor or admin role. EDITOR users can
    only query orders belonging to their own store; ADMIN is unrestricted.

    Calls GET {QPMN_API_URL}/store/{store_id}/orders filtered by
    orderNumber = the order's sourceOrderId (sorted datePurchased DESC)
    and returns the newest matching QPMN order detail verbatim. When the
    detail carries data.logisticsInfo.orderNumber, it is persisted on the
    order row as partner_order_id. Works for orders regardless of
    whether they were accepted by QPMN (404 when QPMN has no match).
    """
    # Outside the try block so the 403 for out-of-scope stores is not
    # swallowed into a 500 by the generic exception handler below.
    scoped_store_id = resolve_scoped_store_id(current_user)
    try:
        order = order_service.get_order_by_id(session, order_id, store_id=scoped_store_id)
        if not order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Order with ID '{order_id}' not found",
            )

        result = order_service.query_qpmn_order(order)
        if not result.get("success"):
            if result.get("not_found"):
                # QPMN answered but has no order with that orderNumber.
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=str(result.get("error")),
                )
            # QPMN-side failure: surface its status code and error body.
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={
                    "message": "QPMN order query failed",
                    "qpmn_status_code": result.get("status_code"),
                    "qpmn_error": result.get("error"),
                },
            )

        # Persist QPMN's partner order number when the detail payload
        # carries one (data.logisticsInfo.orderNumber) — best-effort: a
        # missing or unchanged value leaves the order row untouched.
        logistics_order_number = result.get("partner_order_number")
        if logistics_order_number and logistics_order_number != order.partner_order_id:
            order.partner_order_id = logistics_order_number
            session.add(order)
            session.commit()

        return PlatformOrderQueryResponse(
            success=True,
            orderId=order.order_id,
            storeOrderId=order.store_order_id,
            partnerOrderId=order.partner_order_id,
            status=order.status.value,
            data=result.get("data"),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[API] Query QPMN order failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to query QPMN order: {str(e)}",
        )


@jwt_router.delete("/orders/{order_id}", response_model=PlatformOrderDeleteResponse)
def platform_delete_order(
    order_id: str,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_editor_or_above),
):
    """
    Delete Order (JWT) - Soft-delete an order that was never accepted by QPMN.

    Requires JWT Bearer token with editor or admin role. EDITOR users can
    only delete orders belonging to their own store; ADMIN is unrestricted.

    An order may only be deleted when:
    - it has no ``storeOrderId`` yet (never successfully accepted by QPMN), and
    - its status is ``failed`` or ``cancelled``.

    Deletion is soft: ``is_active`` is set to ``false``, which hides the order
    from queries and frees its ``sourceOrderId`` for re-submission, while the
    row itself is kept for auditing together with an ``order_deleted`` log
    entry recording who deleted it.
    """
    # Outside the try block so the 403 for out-of-scope stores is not
    # swallowed into a 500 by the generic exception handler below.
    scoped_store_id = resolve_scoped_store_id(current_user)
    try:
        order = order_service.get_order_by_id(session, order_id, store_id=scoped_store_id)
        if not order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Order with ID '{order_id}' not found",
            )

        # Condition 1: only orders that were never accepted by QPMN (no
        # store_order_id assigned yet) may be deleted.
        if order.store_order_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Order with ID '{order_id}' has already been accepted by QPMN "
                    f"(storeOrderId='{order.store_order_id}') and cannot be deleted"
                ),
            )

        # Condition 2: only terminal failed/cancelled orders may be deleted;
        # anything else is either still in flight or already beyond recall.
        if order.status not in DELETABLE_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Order with ID '{order_id}' has status '{order.status.value}' and "
                    "cannot be deleted; only failed or cancelled orders without a "
                    "storeOrderId can be deleted"
                ),
            )

        # Soft delete: keep the row (auditing) but hide it from queries and
        # release its source_order_id for re-submission.
        order.is_active = False
        order_service.append_log(
            order, "order_deleted",
            f"Soft-deleted via platform API by user "
            f"'{current_user.username}'; is_active set to false",
            worker="platform_api",
        )
        session.add(order)
        session.commit()

        return PlatformOrderDeleteResponse(
            success=True,
            message=f"Order '{order_id}' deleted",
            orderId=order.order_id,
        )

    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        logger.error(f"[API] Delete order failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete order: {str(e)}",
        )


@jwt_router.post("/orders/{order_id}/refund", response_model=PlatformOrderRefundResponse)
def platform_refund_order(
    order_id: str,
    request: PlatformOrderRefundRequest,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_editor_or_above),
):
    """
    Refund Order (JWT) - Mark an order as refunded and store the refund info.

    Requires JWT Bearer token with editor or admin role. EDITOR users can
    only refund orders belonging to their own store; ADMIN is unrestricted.

    An order may only be refunded when its status is ``shipped``,
    ``returning`` or ``returncompleted``. On success the order moves to the
    terminal ``refunded`` status and the refund details JSON is stored on
    ``order.refund`` together with the gateway's audit fields
    (``applied_by`` / ``applied_at``). No QPMN call is made and OMS/VFS are
    not notified — the refund originates on the platform/OMS side.

    The refund details are accepted either wrapped (``{"refundData":
    {...}}``) or flat (the details object itself as the body, e.g.
    ``{"isFullRefund": false, "items": [...]}`` — what the platform
    frontend sends); see ``PlatformOrderRefundRequest``.

    Every active parallel card of the order is sent a refund alert email to
    the return_rework group (contact Topps Now customer service to confirm
    whether the shipment should be stopped — the email carries a Cancel
    Shipment button linking to the parallel card's order page). Parallel
    cards created while the order is already refunded get the same email at
    submission time instead.
    """
    # Outside the try block so the 403 for out-of-scope stores is not
    # swallowed into a 500 by the generic exception handler below.
    scoped_store_id = resolve_scoped_store_id(current_user)
    try:
        order = order_service.get_order_by_id(session, order_id, store_id=scoped_store_id)
        if not order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Order with ID '{order_id}' not found",
            )

        # Refund details: the documented wrapped form (refundData) wins;
        # otherwise the flat form — the details object sent directly as the
        # body — is collected from the schema's extra fields.
        refund_data = request.refundData
        if refund_data is None:
            refund_data = dict(request.model_extra or {}) or None

        try:
            order, alerted = order_service.refund_order(
                session,
                order,
                refund_data=refund_data,
                initiated_by=current_user.username,
            )
        except OrderNotRefundableError as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e),
            )

        return PlatformOrderRefundResponse(
            success=True,
            message=(
                f"Order '{order.order_id}' refunded; {alerted} active parallel "
                f"card(s) alerted"
            ),
            orderId=order.order_id,
            status=order.status.value,
            refund=order.refund,
            parallelCardsAlerted=alerted,
        )

    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        logger.error(f"[API] Refund order failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to refund order: {str(e)}",
        )


@jwt_router.post("/orders/{order_id}/cancel", response_model=PlatformOrderCancelResponse)
def platform_cancel_order(
    order_id: str,
    session: Session = Depends(get_session),
    current_user: User = Depends(require_editor_or_above),
):
    """
    Cancel Order (JWT) - Cancel an order through the QPMN cancel APIs.

    Requires JWT Bearer token with editor or admin role. EDITOR users can
    only cancel orders belonging to their own store; ADMIN is unrestricted.

    Mirrors the OMS/VFS cancel endpoints: statuses before QPMN review use
    the order-cancel API (§3.3), printready/printed/produced use the
    shipment-cancel API (§3.4); shipped/cancelled/refunded orders are
    rejected (409). On QPMN-confirmed success the order moves to
    ``cancelled``, OMS/VFS are notified per the platform-initiated rules,
    and the status-change email fires.

    Primary use: the parallel-card order page's Cancel Shipment button —
    after the return_rework group confirmed with Topps Now customer service
    that a refunded base card's parallel card should not ship, the platform
    frontend shows the base card's refund record and calls this endpoint
    once the operator confirms the cancellation.
    """
    # Outside the try block so the 403 for out-of-scope stores is not
    # swallowed into a 500 by the generic exception handler below.
    scoped_store_id = resolve_scoped_store_id(current_user)
    try:
        order = order_service.get_order_by_id(session, order_id, store_id=scoped_store_id)
        if not order:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Order with ID '{order_id}' not found",
            )

        try:
            order = order_service.cancel_order(
                session, order, initiated_by=None,
            )
        except OrderNotCancellableError as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(e),
            )
        except QPMNCancelError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(e),
            )

        return PlatformOrderCancelResponse(
            success=True,
            message=f"Order '{order.order_id}' cancelled",
            orderId=order.order_id,
            status=order.status.value,
        )

    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        logger.error(f"[API] Cancel order failed: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to cancel order: {str(e)}",
        )
