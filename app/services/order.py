"""Order service for managing order-related operations."""
import logging
import json
import os
import re
import tempfile
import uuid
import fitz  # PyMuPDF
import base64
import copy
import httpx
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Tuple

from sqlmodel import Session, select
from sqlalchemy import func
from sqlalchemy.orm import attributes

from app.models.notification import NotificationLevel
from app.models.order import Order, OrderStatus, OrderType, OMS_STATUS_MAP
from app.models.address import Address, AddressType
from app.tasks.orders import publish_order, _attach_addresses_to_order, _ADDRESS_FIELDS
from app.services.file import file_service
from app.services.sku_matching import find_sku_by_ref, resolve_design_files, find_parallel_card_sku, design_file_key
from app.services.client import client_service
from app.services.address_mapping import get_state_code, to_iso_country_code
from app.services.order_notifications import (
    enqueue_status_change_email,
    enqueue_return_rework_category_email,
    enqueue_parallel_card_refund_email,
    record_status_change,
    status_notification_level,
)
from app.core.config import settings
from app.core.sentry_alerts import ALERTS, capture_integration_alert
from app.models.webhook_log import WebhookLog, WebhookDirection, WebhookProcessStatus
from app.tasks.notifications import notify_oms, notify_vfs

logger = logging.getLogger(__name__)

_CANCEL_ALERTS = ALERTS["cancel"]
_SHIPMENT_CANCEL_ALERTS = ALERTS["shipment_cancel"]
_RETURN_ALERTS = ALERTS["return"]
_SHIPPING_ALERTS = ALERTS["shipping"]
_CURRENCY_ALERTS = ALERTS["currency"]

# Content-Type value reused in QPMN API request headers
_JSON_CONTENT_TYPE = "application/json"


def _capture_cancel_alert(alert_key: str, order_id: Optional[str] = None, **format_args) -> None:
    """Capture a cancel_qpmn_order failure to Sentry (synchronous, non-Celery)."""
    capture_integration_alert(
        _CANCEL_ALERTS[alert_key], order_id=order_id,
        format_args={"order_id": order_id, **format_args}, component="qpmn_api",
    )


def _capture_shipment_cancel_alert(alert_key: str, order_id: Optional[str] = None, **format_args) -> None:
    """Capture a cancel_qpmn_shipment failure to Sentry (synchronous, non-Celery)."""
    capture_integration_alert(
        _SHIPMENT_CANCEL_ALERTS[alert_key], order_id=order_id,
        format_args={"order_id": order_id, **format_args}, component="qpmn_api",
    )


# OMS reports partial-return line SKUs in the QPMN metadata-sku vocabulary
# (order_data.items[].description, falling back to items[].sku — the same
# value the push wrote into the line-item metadata) with a trailing
# "-QTY<n>" suffix carrying the quantity. Strip the suffix and match on
# that vocabulary. Mirrored in app/services/email_templates.py.
_RETURN_QTY_SUFFIX_RE = re.compile(r"-QTY\d+$", re.IGNORECASE)
_RETURN_QTY_NUM_RE = re.compile(r"-QTY(\d+)$", re.IGNORECASE)


def _return_sku_match_key(oms_sku: Any) -> str:
    """Normalized match key for an OMS return line SKU (suffix stripped)."""
    return _RETURN_QTY_SUFFIX_RE.sub("", str(oms_sku or "")).strip()


def _return_line_match_key(line: Dict[str, Any]) -> str:
    """Match key of an order line: the metadata sku pushed to QPMN."""
    return str(line.get("description") or line.get("sku") or "").strip()


def _partial_return_reason_detail(requested: List[Dict[str, Any]]) -> str:
    """Per-item return detail appended to a partial return's QPMN reason:
    "部分退貨 {sku 無後綴部分} * {QTY 後綴數量 * quantity}".

    OMS line SKUs carry a trailing ``-QTY<n>`` (the per-unit card count of
    a QPMN configurable product — Deck of Size), so the returned magnitude
    is that count times the requested line quantity. A SKU without the
    suffix falls back to the plain requested quantity. Segments are
    "；"-joined when several lines are returned.
    """
    segments: List[str] = []
    for req in requested:
        raw_sku = str(req.get("sku") or "")
        stem = _return_sku_match_key(raw_sku)
        try:
            qty = int(req.get("quantity") or 0)
        except (TypeError, ValueError):
            qty = 0
        match = _RETURN_QTY_NUM_RE.search(raw_sku)
        total = int(match.group(1)) * qty if match else qty
        segments.append(f"部分退貨 {stem} * {total}")
    return "；".join(segments)


def _qpmn_return_items(
    order: Order,
    requested: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """QPMN §3.5 ``items`` entries (``{id, qty}``) for a partial return.

    Maps OMS's SKU-keyed quantities onto the order's QPMN-assigned line ids:
    ``order.store_order_item_ids`` is captured positionally from the
    create-order response, whose line order follows ``order_data["items"]``
    filtered to lines carrying a sku — the same filter
    ``_prepare_order_and_skus`` applies when building the push.

    OMS line SKUs are matched in the QPMN metadata-sku vocabulary: strip the
    trailing ``-QTY<n>`` suffix, then match against the line's
    ``description`` (falling back to its ``sku`` — the exact value the push
    wrote into the line-item metadata, which is what OMS echoes back).
    Validation and the QPMN body both use the returned magnitude — the
    ``-QTY<n>`` suffix count times the requested quantity (Deck of Size
    configurable products; plain quantity when the suffix is absent): the
    request is rejected when that magnitude falls outside 1..ordered, and
    each matched QPMN line is returned whole (``qty: 1``), never partially.

    Raises:
        ValueError: unknown SKU, returned magnitude (QTY suffix ×
            quantity) outside 1..ordered, or the order's QPMN item ids
            missing / not lining up with the pushed lines (mapping
            unavailable).
    """
    qpmn_ids = order.store_order_item_ids or []
    pushed_lines = [
        item for item in (order.order_data or {}).get("items") or []
        if item.get("sku")
    ]
    if not qpmn_ids or len(qpmn_ids) != len(pushed_lines):
        raise ValueError(
            "Partial return cannot be mapped: the order's QPMN item ids "
            f"({len(qpmn_ids)}) do not line up with its pushed line items "
            f"({len(pushed_lines)})"
        )
    # metadata-sku -> [[qpmn_item_id, remaining_capacity], ...] in push order
    capacities: Dict[str, List[List[Any]]] = {}
    for qpmn_id, line in zip(qpmn_ids, pushed_lines):
        capacities.setdefault(_return_line_match_key(line), []).append(
            [qpmn_id, int(line.get("quantity") or 1)]
        )

    entries: List[Dict[str, Any]] = []
    for req in requested:
        raw_sku = str(req.get("sku") or "")
        match_key = _return_sku_match_key(raw_sku)
        try:
            requested_qty = int(req.get("quantity") or 0)
        except (TypeError, ValueError):
            requested_qty = 0
        # 與 reason 明細同一口徑（_partial_return_reason_detail）：退貨量 =
        # "-QTY<n>" 後綴數量 × 請求數量（Deck of Size 每單位卡數），無後綴
        # 時退回請求數量本身。
        qty_suffix_match = _RETURN_QTY_NUM_RE.search(raw_sku)
        if qty_suffix_match is not None and requested_qty:
            returned_qty = int(qty_suffix_match.group(1)) * requested_qty
        else:
            returned_qty = requested_qty
        lines = capacities.get(match_key) if match_key else None
        if not lines:
            raise ValueError(
                f"Partial return SKU '{raw_sku}' (normalized '{match_key}') "
                f"does not match any item of order '{order.source_order_id}'"
            )
        available = sum(cap for _qid, cap in lines)
        if returned_qty < 1 or returned_qty > available:
            # Reject an impossible request (returned magnitude over the
            # ordered amount) before anything reaches QPMN — OMS gets the
            # error via the failed return_qpmn_order result.
            raise ValueError(
                f"Partial return quantity {returned_qty} for SKU '{raw_sku}' must be "
                f"between 1 and the ordered quantity ({available})"
            )
        # 由於QPMN 可配置產品使用了Deck of Size 代替了Quantity，所以只能整個訂單項取消，不能取消部分量，所以只能取消整個訂單項
        # （校驗用乘後的退貨量，QPMN 端每項以 qty=1 整項退回）
        qty = 1
        remaining = qty
        for entry in lines:
            if remaining <= 0:
                break
            take = min(remaining, entry[1])
            if take > 0:
                # §3.5 field name is "qty" (NOT "quantity") — the QPMN DTO
                # marks qty @NotNull, so a wrong key surfaces as
                # FIELD_REQUIRED "must not be null".
                entries.append({"id": entry[0], "qty": take})
                entry[1] -= take
                remaining -= take
    if not entries:
        raise ValueError("Partial return carries no items to return")
    return entries


def _build_qpmn_return_payload(
    return_payload: Dict[str, Any],
    order: Optional[Order] = None,
) -> Dict[str, Any]:
    """Translate OMS's return request body into QPMN's §3.5 return body.

    Full-order returns (OMS's ``isFullReturn=true``, the default) omit
    ``items`` — QPMN treats a missing ``items`` as the whole order, exactly
    matching OMS's semantics.

    Partial returns (``isFullReturn=false``) resolve each requested SKU
    onto the order's QPMN line ids via ``_qpmn_return_items`` — the
    SKU-to-QPMN-item-id mapping TI-72 originally lacked, now built from
    ``order.store_order_item_ids`` (captured at push time). Their ``reason``
    also carries the returned detail appended (see
    ``_partial_return_reason_detail``): "damaged；部分退貨 Hero Card * 4".

    Raises:
        ValueError: unmappable partial returns (unknown SKU, quantity
            above the ordered amount, or missing/misaligned QPMN item ids).
    """
    is_partial = not return_payload.get("isFullReturn", True)
    requested_items = (return_payload.get("items") or []) if is_partial else []
    qpmn_payload: Dict[str, Any] = {}
    reason = str(return_payload.get("reason") or "")

    if is_partial:
        if order is None:
            raise ValueError(
                "Partial return (isFullReturn=false) cannot be mapped "
                "without the order"
            )
        qpmn_payload["items"] = _qpmn_return_items(
            order, requested_items,
        )
        # 部分退貨在 reason 後追加退貨明細（SKU 去後綴 * QTY 後綴數量×quantity）
        detail = _partial_return_reason_detail(requested_items)
        if detail:
            reason = f"{reason}；{detail}" if reason else detail

    if reason:
        qpmn_payload["reason"] = reason

    tracking_number = return_payload.get("trackingNumber")
    if tracking_number:
        qpmn_payload["returnShipments"] = [{
            "trackingNumber": tracking_number,
            "carrierName": return_payload.get("carrierName"),
        }]
    return qpmn_payload


def _capture_return_alert(alert_key: str, order_id: Optional[str] = None, **format_args) -> None:
    """Capture a return_qpmn_order failure to Sentry (synchronous, non-Celery)."""
    capture_integration_alert(
        _RETURN_ALERTS[alert_key], order_id=order_id,
        format_args={"order_id": order_id, **format_args}, component="qpmn_api",
    )


def _capture_shipping_alert(alert_key: str, **format_args) -> None:
    """Capture a fetch_shipping_method_from_qpmn failure to Sentry."""
    capture_integration_alert(
        _SHIPPING_ALERTS[alert_key], format_args=format_args, component="qpmn_api",
    )


def _capture_currency_alert(alert_key: str, **format_args) -> None:
    """Capture a fetch_currency_from_qpmn failure to Sentry."""
    capture_integration_alert(
        _CURRENCY_ALERTS[alert_key], format_args=format_args, component="qpmn_api",
    )


# Statuses that allow updates (order has not reached print-ready stage).
# COOLING_OFF sits between VALIDATED and PROCESSING (client cooling-off
# period) and is still safely editable — nothing has been pushed to QPMN yet.
UPDATABLE_STATUSES = {
    OrderStatus.RECEIVED,
    OrderStatus.PENDING,
    OrderStatus.VALIDATED,
    OrderStatus.COOLING_OFF,
    OrderStatus.PROCESSING,
    OrderStatus.FAILED,
    OrderStatus.ERRORED,
}

# Statuses where QPMN has passed "reviewed" but not yet reached "shipped" —
# cancellation must go through QPMN's shipment-cancel API (§3.4,
# cancel_qpmn_shipment) rather than the order-cancel API (§3.3,
# cancel_qpmn_order, only valid before "reviewed").
SHIPMENT_CANCELLABLE_STATUSES = {
    OrderStatus.PRINTREADY,
    OrderStatus.PRINTED,
    OrderStatus.PRODUCED,
}

# Statuses that do NOT allow cancellation by either QPMN API
NON_CANCELLABLE_STATUSES = {
    OrderStatus.SHIPPED,
    OrderStatus.CANCELLED,
    OrderStatus.RETURNING,
    OrderStatus.RETURN_COMPLETED,
    OrderStatus.REFUNDED,
}

# Statuses from which the platform refund API may be applied: the goods are
# in the customer's hands (shipped / returning / return completed), so the
# refund decision is a business/after-sales action rather than a production
# one. REFUNDED itself is terminal — a refunded order cannot be refunded
# again.
REFUNDABLE_STATUSES = {
    OrderStatus.SHIPPED,
    OrderStatus.RETURNING,
    OrderStatus.RETURN_COMPLETED,
}

# Statuses that allow deletion via the platform API (soft delete): the order
# died in a terminal state without ever being accepted by QPMN, so it is safe
# to hide from queries and free its source_order_id for re-submission.
DELETABLE_STATUSES = {
    OrderStatus.FAILED,
    OrderStatus.CANCELLED,
}

# Statuses that allow a republish via the platform API: the order is either
# freshly received or has died with a retryable failure, so re-running the
# pipeline from the start is safe. Anything else is already in flight or in
# a state that requires a different remedy (cancel / manual fix first).
REPUBLISHABLE_STATUSES = {
    OrderStatus.RECEIVED,
    OrderStatus.FAILED,
}

# Statuses that allow a reorder via the platform API: production has
# finished (or the goods are on their way back), so the order's design
# files are already uploaded to the QPMN file library and its shipping
# address is stored — both prerequisites a reorder reuses.
REORDERABLE_PARENT_STATUSES = {
    OrderStatus.PRODUCED,
    OrderStatus.SHIPPED,
    OrderStatus.RETURNING,
    OrderStatus.RETURN_COMPLETED,
}


class OrderNotCancellableError(ValueError):
    """Raised when the order status does not allow cancellation (HTTP 409)."""
    pass


class QPMNCancelError(ValueError):
    """Raised when the QPMN cancel API call fails (HTTP 404)."""
    def __init__(self, message: str, status_code: Optional[int] = None, error: Any = None):
        super().__init__(message)
        self.qpmn_status_code = status_code
        self.qpmn_error = error


class OrderNotReturnableError(ValueError):
    """Raised when the order status does not allow a return (HTTP 409).

    Only SHIPPED orders can initiate a return via the OMS return API."""
    pass


class OrderNotRefundableError(ValueError):
    """Raised when the order status does not allow a refund (HTTP 409).

    Only SHIPPED / RETURNING / RETURN_COMPLETED orders can be refunded via
    the platform refund API; an already-REFUNDED order cannot be refunded
    again (terminal state)."""
    pass


class QPMNReturnError(ValueError):
    """Raised when the QPMN return API call fails (HTTP 404)."""
    def __init__(self, message: str, status_code: Optional[int] = None, error: Any = None):
        super().__init__(message)
        self.qpmn_status_code = status_code
        self.qpmn_error = error


class ReorderValidationError(ValueError):
    """Raised when a reorder request fails data validation (HTTP 400)."""
    pass


class ReorderConflictError(ValueError):
    """Raised when the computed reorder source_order_id is already taken (HTTP 409)."""
    pass


# Parallel-card sourceOrderId format: "aaaaaaa[-_]b_Sccccc" where "aaaaaaa" is
# the associated base card order's sourceOrderId, "b" the version number and
# "ccccc" the shipping number. The version separator is a hyphen or an
# underscore (both occur in practice):
#   "CN-TEST20260811-1_S1055552"  -> base "CN-TEST20260811"
#   "IVAN-TEST-0004_1_S10098923"  -> base "IVAN-TEST-0004"
_PARALLEL_CARD_RE = re.compile(r"^(.+)[-_](\d+)_S(.+)$")

def parse_parallel_card_id(source_order_id: str) -> Optional[Tuple[str, str, str]]:
    """
    Parse a parallel-card ``source_order_id`` (``aaaaaaa[-_]b_Sccccc``).

    Returns ``(base_source_order_id, version, shipping_number)``, or ``None``
    when the id does not follow the format — ``_S`` must sit between a
    ``-``/``_`` + version digits suffix and a non-empty shipping number.
    """
    match = _PARALLEL_CARD_RE.match(source_order_id)
    if not match:
        return None
    return match.group(1), match.group(2), match.group(3)


# New VFS parallel-card submission format (2026-12 rule change): VFS sends
# the parallel card with a sourceOrderId identical in shape to a base card
# ("<base>_S<shipment>", no "{sep}{version}" segment) and marks it via
# items[].components[].attributes.packType == settings.PARALLEL_CARD_PACK_TYPE
# ("P99" by default). Detection + id construction live here; the STORED id
# is rebuilt as "{base}-{version}_S{shipping}" (version = sequential count
# of the base's parallel cards), so every downstream rule keyed on the
# legacy stored-id format (find_parallel_card_parent / cascade cancel /
# refund alerts / OMS orderNo tails / parallelCardShipment parsing) keeps
# working unchanged.
_VFS_SHIPMENT_TAIL_RE = re.compile(r"^(.+)_S(\d+)$")


def detect_parallel_card_pack_type(items: Any) -> bool:
    """
    True when any line item's component carries
    ``attributes.packType`` equal to the configured parallel-card code
    (``PARALLEL_CARD_PACK_TYPE``, default "P99").

    *items* is the order's line items — Pydantic ``OrderItem`` objects or
    their ``model_dump()`` dicts; components/attributes are read from
    either shape. Empty/missing attributes never match.
    """
    code = (settings.PARALLEL_CARD_PACK_TYPE or "").strip()
    if not code:
        return False
    for item in items or []:
        comps = (
            item.get("components")
            if isinstance(item, dict)
            else getattr(item, "components", None)
        ) or []
        for comp in comps:
            attrs = (
                comp.get("attributes")
                if isinstance(comp, dict)
                else getattr(comp, "attributes", None)
            ) or {}
            if str(attrs.get("packType") or "").strip() == code:
                return True
    return False


def resolve_packtype_parallel_card(
    session: Session,
    submitted_source_order_id: str,
    store_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Resolve a new-rule parallel-card submission into its stored id.

    Input: the RAW VFS sourceOrderId ("<base>_S<shipment>" — same shape a
    base card uses, which is exactly why packType detection is needed).
    The gateway stores the card under the legacy format
    ``"{base}-{version}_S{shipping}"`` where ``version`` is the sequential
    count of the base card's parallel cards (max existing version + 1, so
    cancelled/soft-deleted predecessors never cause id reuse).

    Returns a result dict. ``ok=True`` carries ``base_id`` / ``shipping`` /
    ``version`` / ``stored_id`` / ``parent`` (the base card Order).
    ``ok=False`` carries ``kind`` — "no_suffix" (the id has no ``_S``
    shipment tail, so a parseable stored id cannot be built), "no_base"
    (no active base card order for the stripped base id in this store) or
    "duplicate" (an active parallel card of this base already exists with
    the same shipping number — a VFS retry) — plus ``error`` with the
    caller-facing message and, for duplicates, ``dup_order``.
    """
    match = _VFS_SHIPMENT_TAIL_RE.match(submitted_source_order_id)
    if not match:
        return {
            "ok": False,
            "kind": "no_suffix",
            "error": (
                f"Parallel card sourceOrderId '{submitted_source_order_id}' is "
                f"missing the '_S<shipment number>' suffix — the stored "
                f"parallel-card id cannot be constructed"
            ),
        }
    base_id, shipping_no = match.group(1), match.group(2)

    # The base card lookup mirrors find_parallel_card_parent's base query:
    # exact source_order_id match, active rows only, live (non-cancelled)
    # version first.
    def _lookup_base(live_only: bool) -> Optional[Order]:
        query = select(Order).where(
            Order.source_order_id == base_id,
            Order.is_active.is_(True),
        )
        if live_only:
            query = query.where(Order.status != OrderStatus.CANCELLED)
        if store_id:
            query = query.where(Order.store_id == store_id)
        return session.exec(
            query.order_by(Order.created_at.desc(), Order.id.desc())
        ).first()

    parent = _lookup_base(live_only=True) or _lookup_base(live_only=False)
    if not parent:
        return {
            "ok": False,
            "kind": "no_base",
            "error": (
                f"Parallel card order references unknown base card order "
                f"'{base_id}' (no active order with that sourceOrderId in "
                f"this store)"
            ),
        }

    # Idempotency: a VFS retry of the same submission must NOT mint a new
    # version — an order with the same base order number + shipment number
    # already exists, which submit/validate report as an "order already
    # exists" rejection (same shape as the base-card duplicate error).
    dup = find_parallel_card_by_shipping(session, base_id, shipping_no, store_id=store_id)
    if dup:
        return {
            "ok": False,
            "kind": "duplicate",
            "error": (
                f"Order already exists: a parallel card with base order "
                f"number '{base_id}' and shipment number '{shipping_no}' "
                f"has already been submitted "
                f"(stored sourceOrderId '{dup.source_order_id}', "
                f"order_id '{dup.order_id}')"
            ),
            "dup_order": dup,
        }

    version = next_parallel_card_version(session, base_id, store_id=store_id)
    stored_id = f"{base_id}-{version}_S{shipping_no}"
    return {
        "ok": True,
        "base_id": base_id,
        "shipping": shipping_no,
        "version": version,
        "stored_id": stored_id,
        "parent": parent,
    }


def strip_parallel_card_description_suffix(description: str) -> str:
    """Remove the trailing parallel-card mark from an item description.

    VFS marks parallel-card line items by appending the configured code to
    the description (``"<pack ref>-P99"``, mirroring the components'
    ``attributes.packType`` mark). The gateway strips that suffix at intake
    so the stored description stays the plain product ref — packing
    labels, return emails and QPMN payloads then show it without the
    parallel-card mark. Only a TRAILING ``-{PARALLEL_CARD_PACK_TYPE}`` is
    removed; the suffix is derived from the same environment-configured
    code that drives packType detection, so one setting changes both.
    """
    code = (settings.PARALLEL_CARD_PACK_TYPE or "").strip()
    text = str(description or "")
    suffix = f"-{code}"
    if code and text.endswith(suffix):
        return text[: -len(suffix)]
    return text


def find_parallel_card_by_shipping(
    session: Session,
    base_source_order_id: str,
    shipping_no: str,
    store_id: Optional[str] = None,
) -> Optional[Order]:
    """The live parallel card of *base* whose stored id carries the given
    ``_S<shipping>`` segment (any version), or None — the idempotency check
    for new-rule submissions (same base + same shipment number = retry).

    CANCELLED / ERRORED cards are excluded, mirroring the legacy
    ``check_duplicate`` semantics (terminal-failed orders free the id): a
    cancelled card may be re-produced, landing on the next version number."""
    query = select(Order).where(
        Order.type == OrderType.PARALLEL_CARD,
        Order.source_order_id.like(f"{base_source_order_id}%"),
        Order.status.not_in([OrderStatus.CANCELLED, OrderStatus.ERRORED]),
        Order.is_active.is_(True),
    )
    if store_id:
        query = query.where(Order.store_id == store_id)
    for row in session.exec(query).all():
        parsed = parse_parallel_card_id(row.source_order_id)
        if parsed and parsed[0] == base_source_order_id and parsed[2] == shipping_no:
            return row
    return None


def next_parallel_card_version(
    session: Session,
    base_source_order_id: str,
    store_id: Optional[str] = None,
) -> int:
    """The next sequential version number for a new parallel card of
    *base*: max existing version + 1 (1 when the base has no parallel cards
    yet). Deliberately counts cancelled and soft-deleted cards too — the
    sequence must stay monotonic so a constructed
    ``{base}-{version}_S{shipping}`` id is always fresh."""
    query = select(Order).where(
        Order.type == OrderType.PARALLEL_CARD,
        Order.source_order_id.like(f"{base_source_order_id}%"),
    )
    if store_id:
        query = query.where(Order.store_id == store_id)
    versions = []
    for row in session.exec(query).all():
        parsed = parse_parallel_card_id(row.source_order_id)
        if parsed and parsed[0] == base_source_order_id:
            try:
                versions.append(int(parsed[1]))
            except ValueError:
                pass
    return max(versions, default=0) + 1


def oms_order_no(source_order_id: Optional[str]) -> str:
    """The OMS-facing order number for a stored *source_order_id*.

    VFS submits sourceOrderIds carrying a store prefix (e.g.
    "CN-db98038c-UAT202612011140210001"); the gateway stores them as-is —
    submission-side keying (duplicate checks, parallel-card parents) uses
    the full id. OMS only knows the bare order number, which never
    contains a hyphen, so everything through the LAST hyphen is the
    prefix and is stripped. A parallel-card id is reduced to its base
    first (the whole family shares the base card's OMS order); a
    hyphen-free id passes through unchanged.
    """
    sid = str(source_order_id or "")
    parsed = parse_parallel_card_id(sid)
    base = parsed[0] if parsed else sid
    if "-" in base:
        return base.rsplit("-", 1)[1]
    return base


def oms_notification_order_no(source_order_id: Optional[str]) -> str:
    """The OMS-facing ``orderNo`` for STATUS notifications (API-002).

    Unlike ``oms_order_no`` (address fetches — the whole family shares the
    base card's OMS order), OMS tracks a PARALLEL CARD's status under the
    bare OMS number with the parallel suffix intact: e.g. the parallel
    card ``CN-db98038c-UAT202612011140210001-2_S1305500`` is reported as
    ``UAT202612011140210001-2_S1305500`` — the VFS store prefix is
    stripped, the ``{sep}{version}_S{shipping}`` tail is kept with its
    original separator. A non-parallel id is identical to
    ``oms_order_no``.
    """
    sid = str(source_order_id or "")
    parsed = parse_parallel_card_id(sid)
    if not parsed:
        return oms_order_no(sid)
    base = parsed[0]
    return oms_order_no(base) + sid[len(base):]


# Attribute-code substring identifying the QPMN deck-count attribute
# (e.g. "P_Size_of_deck", "Topps_size_of_deck"): when a legacy line item
# carries it, the ordered quantity moves into its value and the wire qty
# collapses to 1.
_SIZE_OF_DECK_CODE = "size_of_deck"


def _find_size_of_deck_attr(
    attribute_values: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Return the first attribute whose code contains size_of_deck
    (case-insensitive, so the lowercase ``Topps_size_of_deck`` variant
    matches too), if any."""
    for attr in attribute_values or []:
        code = str(attr.get("code") or "").lower()
        if _SIZE_OF_DECK_CODE in code:
            return attr
    return None


# Topps packaging attribute (legacy payload): the slider-box selection is
# derived from the order's total card count (quantity x Size_of_deck for
# deck products, plain quantity otherwise). Small Slider Box holds up to
# 10 cards, Medium Slider Box 11-25; packing is greedy — mediums first
# (up to 25 each), a 1-10 card remainder gets a small box, an 11-24
# remainder one more medium. The value is always an ARRAY of the box
# types used: ["Small Slider Box"], ["Medium Slider Box"] or
# ["Small Slider Box", "Medium Slider Box"].
_TOPPS_PACKAGING_CODE = "Topps_Packaging"
_PACKAGING_SMALL = "Small Slider Box"
_PACKAGING_MEDIUM = "Medium Slider Box"
_PACKAGING_KEYWORD = "Slider Box"


def _find_packaging_attr(attribute_values: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return the Topps_Packaging attribute, but only when its current value
    already names a Slider Box selection (string or list form, e.g.
    "Small Slider Box" or ["Medium Slider Box"]) — any other value is left
    untouched for QPMN to handle."""
    for attr in attribute_values or []:
        if str(attr.get("code") or "") != _TOPPS_PACKAGING_CODE:
            continue
        if _PACKAGING_KEYWORD in str(attr.get("value") or ""):
            return attr
    return None


def parallel_card_item_barcode(order_barcode: str, idx: int, total_digits: int = 15) -> str:
    """Item-level barcode for parallel-card orders: the parent order's QPMN
    store_order_id zero-padded with the 1-based item index so the total is
    fixed at 15 digits (e.g. '4935768626' + '000' + '01' -> '493576862600001').
    Barcodes longer than total_digits - 2 keep a 2-digit index."""
    idx_width = max(total_digits - len(order_barcode), 2)
    return f"{order_barcode}{idx:0{idx_width}d}"


def _extract_logistics_order_number(detail: Any) -> Optional[str]:
    """Extract ``data.logisticsInfo.orderNumber`` from a QPMN store order
    detail payload, as a string; None when the path is absent/empty."""
    if not isinstance(detail, dict):
        return None
    logistics_info = detail.get("logisticsInfo")
    if not isinstance(logistics_info, dict):
        return None
    order_number = logistics_info.get("orderNumber")
    return str(order_number) if order_number else None


class OrderService:
    """Service for handling order-related operations."""

    # ------------------------------------------------------------------
    # Read helpers
    # ------------------------------------------------------------------

    # Whitelist of Order columns the caller may sort by. Anything else is
    # silently ignored so we never hand the caller a raw `order_by` field
    # string — that would be a SQL-injection vector.
    _ALLOWED_SORT = {
        "createdAt": Order.created_at,
        "created_at": Order.created_at,
        "updatedAt": Order.updated_at,
        "updated_at": Order.updated_at,
        "sourceOrderId": Order.source_order_id,
        "source_order_id": Order.source_order_id,
        "status": Order.status,
    }

    def get_all_orders(
        self,
        session: Session,
        store_id: Optional[str] = None,
        page: int = 1,
        pagesize: int = 10,
        statuses: Optional[List[OrderStatus]] = None,
        source_order_id: Optional[str] = None,
        store_order_id: Optional[str] = None,
        partner_order_id: Optional[str] = None,
        created_at_gte: Optional[datetime] = None,
        created_at_lte: Optional[datetime] = None,
        sort_by: Optional[str] = None,
        sort_order: str = "desc",
    ) -> Tuple[List[Order], int, int]:
        """
        Retrieve a paginated list of orders.

        Args:
            statuses: Optional list of order statuses to filter by (IN clause).
            source_order_id: Optional fuzzy match on source_order_id (LIKE %text%).
            store_order_id: Optional fuzzy match on store_order_id (LIKE %text%);
                orders never accepted by QPMN (NULL) never match.
            partner_order_id: Optional fuzzy match on partner_order_id
                (LIKE %text%); orders never queried (NULL) never match.
            created_at_gte: Optional inclusive lower bound on created_at.
            created_at_lte: Optional inclusive upper bound on created_at. Both
                bounds are interpreted as UTC — naive values get tzinfo
                attached automatically to satisfy the timezone-aware column.
            sort_by: Column to sort by (``createdAt`` / ``updatedAt`` /
                ``sourceOrderId`` / ``status``). Any unknown value falls back
                to ``createdAt``.
            sort_order: ``asc`` or ``desc`` (default ``desc``).

        Returns:
            A tuple of (orders, total_count, total_pages).
        """
        # Soft-deleted orders (is_active=false, platform delete API) are
        # hidden from all listings.
        query = select(Order).where(Order.is_active.is_(True))
        if store_id:
            query = query.where(Order.store_id == store_id)
        if statuses:
            query = query.where(Order.status.in_(statuses))
        if source_order_id:
            query = query.where(Order.source_order_id.like(f"%{source_order_id}%"))
        if store_order_id:
            query = query.where(Order.store_order_id.like(f"%{store_order_id}%"))
        if partner_order_id:
            query = query.where(Order.partner_order_id.like(f"%{partner_order_id}%"))
        if created_at_gte is not None:
            gte = created_at_gte if created_at_gte.tzinfo else created_at_gte.replace(tzinfo=timezone.utc)
            query = query.where(Order.created_at >= gte)
        if created_at_lte is not None:
            lte = created_at_lte if created_at_lte.tzinfo else created_at_lte.replace(tzinfo=timezone.utc)
            query = query.where(Order.created_at <= lte)

        # Total count
        total_count = len(session.exec(query).all())
        total_pages = (total_count + pagesize - 1) // pagesize

        # Paginated results
        offset = (page - 1) * pagesize
        sort_col = self._ALLOWED_SORT.get(sort_by) if sort_by else None
        if sort_col is None:
            sort_col = Order.created_at
        direction = sort_col.desc() if (sort_order or "desc").lower() != "asc" else sort_col.asc()
        statement = (
            query
            .offset(offset)
            .limit(pagesize)
            .order_by(direction, Order.id.desc())
        )
        orders = session.exec(statement).all()

        return orders, total_count, total_pages

    def get_order_by_id(
        self,
        session: Session,
        order_id: str,
        store_id: Optional[str] = None,
    ) -> Optional[Order]:
        """
        Retrieve a single order by its internal order_id.

        Soft-deleted orders (``is_active=false``) are treated as gone and
        never returned. Returns the Order if found (and optionally scoped
        to *store_id*), otherwise ``None``.
        """
        query = select(Order).where(
            Order.order_id == order_id,
            Order.is_active.is_(True),
        )
        if store_id:
            query = query.where(Order.store_id == store_id)
        return session.exec(query).first()

    # ------------------------------------------------------------------
    # Write helpers
    # ------------------------------------------------------------------

    def append_log(
        self,
        order: Order,
        action: str,
        message: str,
        *,
        level: str = NotificationLevel.INFO.value,
        worker: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Append a level-tagged entry to ``order.logs`` — the single write
        path for every order log entry.

        Status changes go through ``record_status_change()`` (which resolves
        the level from the target status) and land here too; plain
        operational entries default to ``"info"``. ``extra`` merges
        additional fields into the entry (e.g. ``status_code``, ``fields``).
        Does NOT commit — callers keep their existing add/commit flow.
        """
        if order.logs is None:
            order.logs = []
        entry: Dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "message": message,
            "level": level,
        }
        if worker:
            entry["worker"] = worker
        if extra:
            entry.update(extra)
        order.logs.append(entry)
        attributes.flag_modified(order, "logs")

    def check_duplicate(
        self,
        session: Session,
        source_order_id: str,
        store_id: Optional[str] = None,
    ) -> Optional[Order]:
        """
        Check whether an order with the given *source_order_id* already exists
        (optionally scoped to *store_id*).

        Orders in ``CANCELLED`` or ``ERRORED`` status are excluded — those
        statuses free up the ``source_order_id`` for reuse (e.g. the
        artwork-update flow cancels an order and immediately re-creates one
        with the same ``source_order_id``). Soft-deleted orders
        (``is_active=false``) are excluded for the same reason: once deleted
        through the platform API the ``source_order_id`` is released for
        re-submission.

        Returns the existing Order if found, otherwise ``None``.
        """
        query = select(Order).where(
            Order.source_order_id == source_order_id,
            Order.status.not_in([OrderStatus.CANCELLED, OrderStatus.ERRORED]),
            Order.is_active.is_(True),
        )
        if store_id:
            query = query.where(Order.store_id == store_id)
        return session.exec(query).first()

    def find_parallel_card_parent(
        self,
        session: Session,
        source_order_id: str,
        store_id: Optional[str] = None,
    ) -> Optional[Order]:
        """
        Detect a parallel-card order and resolve its base card.

        A parallel-card ``source_order_id`` follows the format
        ``aaaaaaa[-_]b_Sccccc`` (e.g. ``CN-TEST20260811-1_S1055552`` or
        ``IVAN-TEST-0004_1_S10098923``): only the ``aaaaaaa`` part (without
        the version suffix) is the associated base card order's
        ``source_order_id``. When that base card order exists (optionally
        scoped to *store_id*), the incoming order is a parallel card of it.

        Soft-deleted rows (``is_active=False``) are invisible — a soft
        delete releases the source_order_id. Among the remaining versions
        of a design-change family (same source_order_id, old rows
        CANCELLED, newest one live), the LIVE row wins (newest first), so
        status checks — e.g. the webhook's "is the base cancelled?"
        auto-cancel gate, address/barcode inheritance — answer for the
        CURRENT base; the latest cancelled row is the fallback when every
        version is cancelled (the family still exists, so the parallel
        card is still detected — TI-97's push-then-auto-cancel flow).

        Returns the matched base card Order, otherwise ``None``.
        """
        parsed = parse_parallel_card_id(source_order_id)
        if not parsed:
            return None
        base_id = parsed[0]

        def _lookup(live_only: bool) -> Optional[Order]:
            query = select(Order).where(
                Order.source_order_id == base_id,
                Order.is_active.is_(True),
            )
            if live_only:
                query = query.where(Order.status != OrderStatus.CANCELLED)
            if store_id:
                query = query.where(Order.store_id == store_id)
            return session.exec(
                query.order_by(Order.created_at.desc(), Order.id.desc())
            ).first()

        return _lookup(live_only=True) or _lookup(live_only=False)

    def find_parallel_cards_for_base(
        self,
        session: Session,
        base_source_order_id: str,
        store_id: Optional[str] = None,
    ) -> List[Order]:
        """
        Find the active parallel-card orders of a base card order.

        The reverse lookup of ``find_parallel_card_parent``: a parallel
        card's ``source_order_id`` starts with its base card's
        ``source_order_id``, so candidates are narrowed by a prefix match
        and then verified exactly via ``parse_parallel_card_id`` — the
        regex is greedy, so a plain prefix match would also hit sibling
        bases (``BASE2-1_S1`` has base ``BASE2``, not ``BASE``).

        Only active (``is_active``), non-terminal orders are returned:
        ``CANCELLED`` / ``ERRORED`` cards are excluded — a cancelled
        parallel card needs no further action, and errored ones never
        reached QPMN.
        """
        prefix = f"{base_source_order_id}%"
        query = select(Order).where(
            Order.type == OrderType.PARALLEL_CARD,
            Order.source_order_id.like(prefix),
            Order.status.not_in([OrderStatus.CANCELLED, OrderStatus.ERRORED]),
            Order.is_active.is_(True),
        )
        if store_id:
            query = query.where(Order.store_id == store_id)
        candidates = session.exec(query).all()
        return [
            order for order in candidates
            if (parsed := parse_parallel_card_id(order.source_order_id))
            and parsed[0] == base_source_order_id
        ]

    def create_order(
        self,
        session: Session,
        *,
        source_account: str,
        source_order_id: str,
        destination: Dict[str, Any],
        order_data: Dict[str, Any],
        store_id: Optional[str] = None,
        order_type: OrderType = OrderType.BASE_CARD,
        version: Optional[int] = None,
        files: Optional[Dict[str, Any]] = None,
        address_rows: Optional[List[Address]] = None,
    ) -> Order:
        """
        Create a new order, persist it, and enqueue the Celery publish task.

        *version* seeds ``Order.version``. An explicit value wins (recreated
        orders pass the cancelled order's version + 1). ``None`` (the
        default) auto-increments: the new order takes the highest version
        among same-``source_order_id`` predecessors (store-scoped, any
        status) plus one, so a design-change re-submission after a
        cancellation lands on version N+1 and its QPMN-facing
        externalOrderNumber gets a ``-vN`` suffix — QPMN keeps
        externalOrderNumber unique even for cancelled orders. First
        submissions (no predecessors) stay at version 1.

        PARALLEL_CARD orders are the exception: their version number is
        embedded in the stored id ("{base}-{version}_S{shipping}") and each
        card's id is unique, so the same-id predecessor lookup would always
        derive 1. Instead the version field is taken from the id's version
        segment — the base card's sequential parallel-card count for
        new-rule (packType) submissions, the submitted segment for legacy
        ones — keeping ``Order.version`` consistent with the version No
        in sourceOrderId.

        *files* pre-populates ``order.files`` (rework orders reuse the
        parent's QPMN file-library entries instead of re-downloading the
        expired OSS URLs in items[].components[].path; publish_order skips
        its download/upload block for REWORK).

        *address_rows* inserts Address rows keyed to the new order_id in
        the same commit (rework orders pre-place the copied/overridden
        parent address so validate_order can skip the OMS fetch). Rows'
        ``order_id`` is overwritten here — callers build them without
        knowing the generated UUID.

        Returns the newly created Order.
        """
        order_id = str(uuid.uuid4())

        if version is None:
            if order_type == OrderType.PARALLEL_CARD:
                # Parallel cards: version comes from the id's version
                # segment ("{base}-{N}_S{shipping}") so Order.version stays
                # consistent with the version No in sourceOrderId — the
                # same-id predecessor lookup would always derive 1 (each
                # card's id is unique).
                parsed = parse_parallel_card_id(source_order_id)
                try:
                    version = int(parsed[1]) if parsed else 1
                except ValueError:
                    version = 1
            else:
                predecessor_query = select(func.max(Order.version)).where(
                    Order.source_order_id == source_order_id
                )
                if store_id:
                    predecessor_query = predecessor_query.where(Order.store_id == store_id)
                max_version = session.exec(predecessor_query).first()
                version = (max_version or 0) + 1

        # create_order sets the initial RECEIVED on the constructor (not via
        # record_status_change, which only fits transitions of a persisted
        # order), so seed the level-tagged order.logs entry here and dispatch
        # the notification after commit. from_status is None — the order has
        # no previous status yet (rendered as "new" in the email).
        received_level = status_notification_level(OrderStatus.RECEIVED)
        received_msg = f"Order received from {source_account}"

        # Parallel-card intake normalization: VFS marks parallel-card line
        # items with a trailing "-P99" on the description (the same code as
        # the packType mark). Strip it from the STORED order_data so packing
        # labels, return emails and QPMN payloads carry the plain product
        # ref. Only trailing suffixes; base-card orders are untouched.
        if order_type == OrderType.PARALLEL_CARD and isinstance(order_data, dict):
            items = order_data.get("items")
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and isinstance(item.get("description"), str):
                        item["description"] = strip_parallel_card_description_suffix(
                            item["description"]
                        )

        order = Order(
            order_id=order_id,
            source_account=source_account,
            source_order_id=source_order_id,
            destination=destination,
            source={
                "name": source_account,
                "submitted_at": datetime.now(timezone.utc).isoformat(),
            },
            order_data=order_data,
            status=OrderStatus.RECEIVED,
            version=version,
            store_id=store_id,
            type=order_type,
        )
        if files is not None:
            order.files = files
        self.append_log(order, "order_created", received_msg, level=received_level.value)

        session.add(order)
        if address_rows:
            for row in address_rows:
                row.order_id = order_id
                session.add(row)
        session.commit()
        session.refresh(order)
        enqueue_status_change_email(
            session, order, None, OrderStatus.RECEIVED, received_level, received_msg
        )

        # Enqueue Celery task
        task_payload = {
            "order_id": order.order_id,
            "source_order_id": order.source_order_id,
            "status": order.status.value,
            "created_at": order.created_at.isoformat() if order.created_at else None,
        }
        publish_order.apply_async(args=[task_payload])

        logger.info("[OrderService] Created order %s (source=%s, version=%s)", order_id, source_order_id, version)
        return order

    def create_reorder_order(
        self,
        session: Session,
        *,
        parent: Order,
        selectors: Optional[List[Dict[str, Any]]] = None,
        ship_to: Optional[Dict[str, Any]] = None,
        created_by: str,
    ) -> Order:
        """
        Create a reorder of *parent* — a new production order that reuses the
        parent's QPMN file-library design files and shipping address.

        Only BASE_CARD parents may be reworked: a rework order itself (or a
        parallel card) is rejected with ReorderValidationError.

        The new ``source_order_id`` is ``RE-{sequence}-{parent source_order_id}``
        where the sequence is the highest existing value on that parent's
        reorder chain — any status, soft-deleted included — plus one, so ids
        are never reused even after cancellations.

        *selectors* (list of ``{sourceItemId | itemIndex, quantity}`` dicts)
        picks a subset of the parent's items; ``None``/empty reorders every
        item at its original quantity. *ship_to* (VFS wire-format shipTo
        dict) overrides the delivery address; without it the parent's stored
        addresses are copied. Neither the parent's items nor its QPMN-pushed
        state is modified.

        Raises:
            ReorderValidationError: item/quantity/file/address validation
                failure (HTTP 400 from the platform endpoint).
            ReorderConflictError: the computed source_order_id is already
                taken by an active order (HTTP 409).

        The created order enters the normal publish → validate → push
        pipeline (publish_order skips its file download block for REWORK —
        the pre-populated files ARE the design files — and validate_order
        skips the OMS address fetch, whose orderNo would be the RE- id OMS
        does not know).
        """
        if parent.type != OrderType.BASE_CARD:
            raise ReorderValidationError(
                f"Order with type '{parent.type.value}' cannot be reworked; "
                "only base_card orders can be reworked"
            )

        # ① Root of the reorder chain: the parent base order itself.
        root = parent.source_order_id

        # ② Serialize concurrent reorders of the same root chain: the row
        # lock is held until create_order's commit below, so a second
        # request computing the sequence must wait and then sees this row.
        lock_query = select(Order).where(Order.source_order_id == root).with_for_update()
        if parent.store_id:
            lock_query = lock_query.where(Order.store_id == parent.store_id)
        else:
            lock_query = lock_query.where(Order.store_id.is_(None))
        session.exec(lock_query).all()

        # ③ Sequence = max over the root's reorder chain (any status, soft
        # deleted included — cancelled reorders never release their number)
        # + 1.
        seq_query = select(Order.source_order_id).where(Order.source_order_id.like("RE-%"))
        if parent.store_id:
            seq_query = seq_query.where(Order.store_id == parent.store_id)
        else:
            seq_query = seq_query.where(Order.store_id.is_(None))
        chain_rows = session.exec(seq_query).all()
        seq_pattern = re.compile(rf"^RE-(\d+)-{re.escape(root)}$")
        max_seq = 0
        for sid in chain_rows:
            match = seq_pattern.match(sid or "")
            if match:
                max_seq = max(max_seq, int(match.group(1)))
        sequence = max_seq + 1
        new_source_order_id = f"RE-{sequence}-{root}"

        duplicate = self.check_duplicate(session, new_source_order_id, store_id=parent.store_id)
        if duplicate:
            raise ReorderConflictError(
                f"Source order id '{new_source_order_id}' is already taken by an active "
                f"order (order_id='{duplicate.order_id}')"
            )

        # ④ Item subset (keeping the parent's ordering).
        parent_items = (parent.order_data or {}).get("items") or []
        selected: List[Tuple[int, Dict[str, Any], int]] = []
        if selectors:
            used_indexes: set = set()
            for sel in selectors:
                if sel.get("sourceItemId") is not None and sel.get("itemIndex") is not None:
                    raise ReorderValidationError(
                        "Exactly one of sourceItemId or itemIndex must be provided per item"
                    )
                if sel.get("sourceItemId") is not None:
                    needle = str(sel["sourceItemId"])
                    matched = next(
                        (
                            idx for idx, item in enumerate(parent_items)
                            if item.get("sourceItemId") is not None
                            and str(item.get("sourceItemId")) == needle
                        ),
                        None,
                    )
                    if matched is None:
                        raise ReorderValidationError(
                            f"No parent item with sourceItemId '{sel['sourceItemId']}'"
                        )
                elif sel.get("itemIndex") is not None:
                    matched = int(sel["itemIndex"])
                    if matched >= len(parent_items):
                        raise ReorderValidationError(
                            f"itemIndex {matched} is out of range (parent order has "
                            f"{len(parent_items)} item(s))"
                        )
                else:
                    raise ReorderValidationError(
                        "Exactly one of sourceItemId or itemIndex must be provided per item"
                    )
                if matched in used_indexes:
                    raise ReorderValidationError(
                        f"Parent item {matched} is selected more than once"
                    )
                used_indexes.add(matched)
                parent_qty = parent_items[matched].get("quantity") or 1
                qty = int(sel.get("quantity") or 1)
                if qty < 1 or qty > parent_qty:
                    raise ReorderValidationError(
                        f"Quantity {qty} for parent item {matched} must be between 1 and "
                        f"the parent item's quantity ({parent_qty})"
                    )
                selected.append((matched, parent_items[matched], qty))
            selected.sort(key=lambda entry: entry[0])
        else:
            for idx, item in enumerate(parent_items):
                selected.append((idx, item, item.get("quantity") or 1))

        if not selected:
            raise ReorderValidationError("Parent order has no items to reorder")

        # ⑤ order_data: deep copy with the new id, a subset of items, and
        # reorder metadata. postbackAddress is dropped — reorder status
        # changes are never posted back to VFS.
        new_order_data: Dict[str, Any] = copy.deepcopy(parent.order_data or {})
        new_order_data["sourceOrderId"] = new_source_order_id
        new_order_data["postbackAddress"] = None
        new_items: List[Dict[str, Any]] = []
        new_files: Dict[str, Any] = {}
        for new_index, (parent_index, parent_item, qty) in enumerate(selected):
            new_item = copy.deepcopy(parent_item)
            new_item["quantity"] = qty
            new_items.append(new_item)

            # Design files: reuse the parent's QPMN file-library entries.
            # Reading uses the parent's item/index (exactly what the parent's
            # own push consumed), writing re-keys for the new subset — both
            # sides go through the shared design_file_key helpers, so items
            # without sourceItemId (index-composite keys) remap correctly.
            sku_ref = parent_item.get("sku")
            if not sku_ref:
                raise ReorderValidationError(
                    f"Parent item {parent_index} has no sku and cannot be reworked"
                )
            sku = find_sku_by_ref(
                session, sku_ref, active_only=False, match_internal_id=True,
                store_id=parent.store_id,
            )
            if not sku:
                raise ReorderValidationError(
                    f"SKU '{sku_ref}' of parent item {parent_index} cannot be resolved"
                )
            item_files = resolve_design_files(
                parent.files or {}, parent_item, sku.sku_id, parent_index
            )
            if not item_files:
                raise ReorderValidationError(
                    f"Parent order has no uploaded design files for item {parent_index} "
                    f"(sku '{sku_ref}')"
                )
            new_files[design_file_key(new_item, sku.sku_id, new_index)] = copy.deepcopy(item_files)
        new_order_data["items"] = new_items
        if ship_to:
            shipments = new_order_data.get("shipments") or []
            if shipments and isinstance(shipments[0], dict):
                shipments[0] = copy.deepcopy(shipments[0])
                shipments[0]["shipTo"] = copy.deepcopy(ship_to)
            new_order_data["shipments"] = shipments
        new_order_data["rework"] = {
            "root": root,
            "sequence": sequence,
            "parent_order_id": parent.order_id,
            "parent_source_order_id": parent.source_order_id,
            "parent_store_order_id": parent.store_order_id,
            "full": not bool(selectors),
            "created_by": created_by,
        }

        # ⑥ Address rows, keyed to the new order_id by create_order.
        address_rows: List[Address] = []
        parent_address_rows = session.exec(
            select(Address).where(Address.order_id == parent.order_id)
        ).all()
        if ship_to:
            address_rows.append(Address(
                country=ship_to.get("isoCountry") or ship_to.get("country"),
                state=ship_to.get("state"),
                city=ship_to.get("town"),
                address1=ship_to.get("address1"),
                address2=ship_to.get("address2"),
                postcode=ship_to.get("postcode"),
                first_name=ship_to.get("name"),
                phone=ship_to.get("phone"),
                email=ship_to.get("email"),
                company=ship_to.get("companyName"),
                type=AddressType.DELIVERY,
            ))
            parent_billing = next(
                (a for a in parent_address_rows if a.type == AddressType.BILLING), None
            )
            if parent_billing is not None:
                address_rows.append(Address(
                    **{field: getattr(parent_billing, field) for field in _ADDRESS_FIELDS},
                    type=AddressType.BILLING,
                ))
        else:
            if not any(a.type == AddressType.DELIVERY for a in parent_address_rows):
                raise ReorderValidationError(
                    "Parent order has no stored delivery address to copy"
                )
            for row in parent_address_rows:
                address_rows.append(Address(
                    **{field: getattr(row, field) for field in _ADDRESS_FIELDS},
                    type=row.type,
                ))

        # ⑦ Create — single atomic commit covers the order row, files and
        # address rows; publish_order picks it up from there.
        order = self.create_order(
            session,
            source_account=parent.source_account,
            source_order_id=new_source_order_id,
            destination=copy.deepcopy(parent.destination) or {"name": parent.source_account},
            order_data=new_order_data,
            store_id=parent.store_id,
            order_type=OrderType.REWORK,
            files=new_files,
            address_rows=address_rows,
        )

        rework_msg = (
            f"Rework of order {parent.source_order_id} (root {root}, sequence {sequence}) "
            f"created via platform API by user '{created_by}'"
        )
        self.append_log(
            order, "order_rework_created", rework_msg, worker="platform_api",
            extra={
                "rework_sequence": sequence,
                "rework_root": root,
                "parent_order_id": parent.order_id,
            },
        )
        session.add(order)
        session.commit()

        logger.info(
            "[OrderService] Created rework %s of parent %s (root=%s, sequence=%s)",
            order.order_id, parent.order_id, root, sequence,
        )
        return order

    def update_order(
        self,
        session: Session,
        order: Order,
        *,
        destination: Optional[Dict[str, Any]] = None,
        order_data: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Order, List[str]]:
        """
        Update an existing order's destination and/or order_data.

        The order must be in an *updatable* status.

        Returns:
            A tuple of (updated Order, list of changed field names).

        Raises:
            ValueError: If the order status does not allow updates.
        """
        if order.status not in UPDATABLE_STATUSES:
            raise ValueError(
                f"Cannot update order with status '{order.status.value}'."
            )

        changes: List[str] = []

        if destination is not None:
            order.destination = destination
            changes.append("destination")

        if order_data is not None:
            order.order_data = order_data
            changes.append("orderData")

        if not changes:
            raise ValueError("At least one of 'destination' or 'orderData' must be provided.")

        # Bump version and record log
        order.version += 1
        self.append_log(order, "updated", f"Updated fields: {', '.join(changes)}", extra={"fields": changes})

        session.add(order)
        session.commit()
        session.refresh(order)

        logger.info("[OrderService] Updated order %s fields: %s", order.order_id, changes)
        return order, changes

    def cancel_qpmn_order(self, order: Order) -> Dict[str, Any]:
        """
        Call QPMN cancel API to cancel the order on the QPMN side.

        PUT {QPMN_OPEN_API_URL}/orders/{store_order_id}/cancel
        Authorization: Basic {store_token}

        Returns:
            A dict with keys:
            - ``success``: True only when QPMN returns HTTP 200 with ``success=true``.
            - ``status_code``: HTTP status code from QPMN.
            - ``data``: Response body data (on success).
            - ``error``: Error message (on failure).
        """
        # No store_order_id means the order was never pushed to QPMN,
        # so there is nothing to cancel on the QPMN side — treat as success.
        if not order.store_order_id:
            logger.info("[OrderService] Order %s has no store_order_id (never pushed to QPMN), skip cancel API call", order.order_id)
            return {"success": True, "status_code": None, "data": None, "skipped": True}

        store_key = client_service.get_store_key_by_id(order.store_id) if order.store_id else None
        if not store_key:
            logger.warning("[OrderService] No store_key for order %s, cannot call QPMN cancel API", order.order_id)
            _capture_cancel_alert("NO_STORE_KEY", order.order_id, store_id=order.store_id)
            return {"success": False, "status_code": None, "error": "No store_key configured"}

        _, open_api_base = client_service.get_qpmn_urls(order.store_id)
        api_url = f"{open_api_base}/orders/{order.store_order_id}/cancel"
        headers = {
            "Authorization": f"Basic {store_key}",
            "Content-Type": _JSON_CONTENT_TYPE,
        }

        logger.info(
            "[OrderService] Calling QPMN cancel API for order %s (store_order_id=%s)",
            order.order_id,
            order.store_order_id,
        )

        try:
            with httpx.Client(timeout=30.0, follow_redirects=True) as client:
                response = client.put(api_url, headers=headers)
        except httpx.TimeoutException:
            logger.error("[OrderService] QPMN cancel API timeout for order %s", order.order_id)
            _capture_cancel_alert("TIMEOUT", order.order_id)
            return {"success": False, "status_code": None, "error": "QPMN API timeout"}
        except Exception as exc:
            logger.error("[OrderService] QPMN cancel API request failed for order %s: %s", order.order_id, exc)
            _capture_cancel_alert("REQUEST_FAILED", order.order_id, exc=exc)
            return {"success": False, "status_code": None, "error": str(exc)}
        # Non-200 responses are failures
        if response.status_code != 200:
            error_body = None
            try:
                error_body = response.json()
            except Exception:
                error_body = response.text
            logger.warning(
                "[OrderService] QPMN cancel API returned %s for order %s: %s",
                response.status_code,
                order.order_id,
                error_body,
            )
            _capture_cancel_alert("REJECTED_HTTP", order.order_id, status_code=response.status_code, error_body=error_body)
            return {
                "success": False,
                "status_code": response.status_code,
                "error": error_body,
            }

        body = response.json()
        if not body.get("success"):
            logger.warning(
                "[OrderService] QPMN cancel API returned success=false for order %s: %s",
                order.order_id,
                body,
            )
            _capture_cancel_alert("REJECTED_SUCCESS_FALSE", order.order_id, body=body)
            return {
                "success": False,
                "status_code": 200,
                "error": body,
            }

        logger.info("[OrderService] QPMN cancel API succeeded for order %s", order.order_id)
        return {
            "success": True,
            "status_code": 200,
            "data": body.get("data"),
        }

    def query_qpmn_order(self, order: Order) -> Dict[str, Any]:
        """
        Fetch the live order state from QPMN's store order list API.

        GET {QPMN_API_URL}/store/{store_id}/orders
            ?page=1&limit=20
            &filter=[{"name":"orderNumber","type":"string","value":"<source_order_id>"}]
            &sort=[{"property":"datePurchased","direction":"DESC"}]
        Authorization: Basic {store_token}

        The response is a paginated list; the first entry (newest first,
        datePurchased DESC) is returned as the order detail.

        Returns the same result shape as ``cancel_qpmn_order``:
        - ``success``: True only when a matching QPMN order was found.
        - ``status_code``: HTTP status code from QPMN.
        - ``data``: The QPMN order detail (on success).
        - ``partner_order_number``: ``data.logisticsInfo.orderNumber``
          extracted from the detail (on success, None when absent) — the
          callers persist it as ``Order.partner_order_id``.
        - ``error``: Error message/body (on failure). ``not_found`` is True
          when QPMN returned no order with that orderNumber.
        """
        store_key = client_service.get_store_key_by_id(order.store_id) if order.store_id else None
        if not store_key:
            logger.warning(
                "[OrderService] No store_key for order %s, cannot call QPMN order query API",
                order.order_id,
            )
            return {"success": False, "status_code": None, "error": "No store_key configured"}

        api_base, _ = client_service.get_qpmn_urls(order.store_id)
        api_url = f"{api_base.rstrip('/')}/store/orders"
        # Filter/sort are JSON arrays carried as query params (URL-encoded
        # by httpx, matching QPMN's store console requests).
        params = {
            "page": 1,
            "limit": 20,
            "filter": json.dumps(
                [{"name": "orderNumber", "type": "string", "value": order.source_order_id}],
                separators=(",", ":"),
            ),
            "sort": json.dumps(
                [{"property": "datePurchased", "direction": "DESC"}],
                separators=(",", ":"),
            ),
        }
        headers = {
            "Authorization": f"Basic {store_key}",
            "Content-Type": _JSON_CONTENT_TYPE,
        }

        logger.info(
            "[OrderService] Calling QPMN store orders API for order %s "
            "(orderNumber=%s, store_id=%s)",
            order.order_id,
            order.source_order_id,
            order.store_id,
        )

        try:
            with httpx.Client(timeout=30.0, follow_redirects=True) as client:
                response = client.get(api_url, headers=headers, params=params)
        except httpx.TimeoutException:
            logger.error("[OrderService] QPMN order query API timeout for order %s", order.order_id)
            return {"success": False, "status_code": None, "error": "QPMN API timeout"}
        except Exception as exc:
            logger.error(
                "[OrderService] QPMN order query API request failed for order %s: %s",
                order.order_id,
                exc,
            )
            return {"success": False, "status_code": None, "error": str(exc)}

        # Non-200 responses are failures
        if response.status_code != 200:
            error_body = None
            try:
                error_body = response.json()
            except Exception:
                error_body = response.text
            logger.warning(
                "[OrderService] QPMN order query API returned %s for order %s: %s",
                response.status_code,
                order.order_id,
                error_body,
            )
            return {
                "success": False,
                "status_code": response.status_code,
                "error": error_body,
            }

        try:
            body = response.json()
        except Exception:
            logger.warning(
                "[OrderService] QPMN order query API returned non-JSON body for order %s: %s",
                order.order_id,
                response.text[:500],
            )
            return {"success": False, "status_code": 200, "error": response.text[:500]}

        # Unwrap the standard QPMN {"success": ..., "data": ...} wrapper when
        # present; the payload itself is a paginated list with "content".
        payload = body
        if isinstance(body, dict) and isinstance(body.get("data"), (dict, list)):
            if body.get("success") is False:
                logger.warning(
                    "[OrderService] QPMN order query API returned success=false for order %s: %s",
                    order.order_id,
                    body,
                )
                return {"success": False, "status_code": 200, "error": body}
            payload = body["data"]
        if isinstance(payload, dict):
            content = payload.get("content")
        elif isinstance(payload, list):
            content = payload
        else:
            content = None
        if not content:
            logger.info(
                "[OrderService] QPMN returned no order with orderNumber '%s' for order %s",
                order.source_order_id,
                order.order_id,
            )
            return {
                "success": False,
                "status_code": 200,
                "not_found": True,
                "error": (
                    f"No QPMN order found with orderNumber '{order.source_order_id}' "
                    f"in store '{order.store_id}'"
                ),
            }
        # datePurchased DESC: the first entry is the newest match.
        detail = content[0]
        return {
            "success": True,
            "status_code": 200,
            "data": detail,
            "partner_order_number": _extract_logistics_order_number(detail),
        }

    def cancel_qpmn_shipment(self, order: Order) -> Dict[str, Any]:
        """
        Call QPMN's shipment-cancel API (§3.4) to cancel the shipment of an
        order that has already passed "reviewed" but not yet reached
        "shipped" — ``cancel_qpmn_order`` (§3.3) only works before "reviewed",
        so orders in ``SHIPMENT_CANCELLABLE_STATUSES`` must use this instead.

        POST {QPMN_OPEN_API_URL}/orders/{store_order_id}/shipment/cancel
        Authorization: Basic {store_token}

        Returns the same result shape as ``cancel_qpmn_order``.
        """
        if not order.store_order_id:
            logger.info("[OrderService] Order %s has no store_order_id (never pushed to QPMN), skip shipment-cancel API call", order.order_id)
            return {"success": True, "status_code": None, "data": None, "skipped": True}

        store_key = client_service.get_store_key_by_id(order.store_id) if order.store_id else None
        if not store_key:
            logger.warning("[OrderService] No store_key for order %s, cannot call QPMN shipment-cancel API", order.order_id)
            _capture_shipment_cancel_alert("NO_STORE_KEY", order.order_id, store_id=order.store_id)
            return {"success": False, "status_code": None, "error": "No store_key configured"}

        api_url = f"{settings.QPMN_OPEN_API_URL}/orders/{order.store_order_id}/shipment/cancel"
        headers = {
            "Authorization": f"Basic {store_key}",
            "Content-Type": _JSON_CONTENT_TYPE,
        }

        logger.info(
            "[OrderService] Calling QPMN shipment-cancel API for order %s (store_order_id=%s)",
            order.order_id,
            order.store_order_id,
        )

        try:
            with httpx.Client(timeout=30.0, follow_redirects=True) as client:
                response = client.post(api_url, headers=headers)
        except httpx.TimeoutException:
            logger.error("[OrderService] QPMN shipment-cancel API timeout for order %s", order.order_id)
            _capture_shipment_cancel_alert("TIMEOUT", order.order_id)
            return {"success": False, "status_code": None, "error": "QPMN API timeout"}
        except Exception as exc:
            logger.error("[OrderService] QPMN shipment-cancel API request failed for order %s: %s", order.order_id, exc)
            _capture_shipment_cancel_alert("REQUEST_FAILED", order.order_id, exc=exc)
            return {"success": False, "status_code": None, "error": str(exc)}

        # Non-200 responses are failures
        if response.status_code != 200:
            error_body = None
            try:
                error_body = response.json()
            except Exception:
                error_body = response.text
            logger.warning(
                "[OrderService] QPMN shipment-cancel API returned %s for order %s: %s",
                response.status_code,
                order.order_id,
                error_body,
            )
            _capture_shipment_cancel_alert("REJECTED_HTTP", order.order_id, status_code=response.status_code, error_body=error_body)
            return {
                "success": False,
                "status_code": response.status_code,
                "error": error_body,
            }

        body = response.json()
        if not body.get("success"):
            logger.warning(
                "[OrderService] QPMN shipment-cancel API returned success=false for order %s: %s",
                order.order_id,
                body,
            )
            _capture_shipment_cancel_alert("REJECTED_SUCCESS_FALSE", order.order_id, body=body)
            return {
                "success": False,
                "status_code": 200,
                "error": body,
            }

        logger.info("[OrderService] QPMN shipment-cancel API succeeded for order %s", order.order_id)
        return {
            "success": True,
            "status_code": 200,
            "data": body.get("data"),
        }

    def cancel_order(
        self,
        session: Session,
        order: Order,
        initiated_by: Optional[str] = None,
    ) -> Order:
        """
        Cancel an existing order.

        Calls the QPMN order-cancel API (§3.3) before "reviewed", or the
        shipment-cancel API (§3.4, SHIPMENT_CANCELLABLE_STATUSES) once past
        "reviewed" but before "shipped". Only when QPMN returns HTTP 200 with
        ``success=true`` does the local order status change to CANCELLED.
        All results (request, response, success/failure) are appended to
        ``order.logs``.

        Args:
            initiated_by: Who requested the cancellation — ``"vfs"`` or
                ``"oms"`` (the explicit cancel APIs); ``None`` for internal
                cancels (e.g. the content-update recreate). Drives who gets
                notified once QPMN confirms:
                - ``"vfs"``: notify VFS only — the cancelled event is never
                  pushed to OMS (the cancellation came from the VFS side;
                  an OMS-side push would confuse its order state)
                - ``"oms"``: notify OMS; VFS only when OMS_CANCEL_NOTIFY_VFS
                - ``None``: notify BOTH VFS and OMS only when
                  CONTENT_CANCEL_NOTIFY
                QPMN-initiated cancels notify both via the webhook handler
                instead and never pass through here.

        Raises:
            ValueError: If the order status does not allow cancellation, or
                if the QPMN cancel API call fails.
        """
        if order.status in NON_CANCELLABLE_STATUSES:
            self.append_log(
                order, "cancel_rejected",
                f"Cannot cancel order with status '{order.status.value}'.",
            )
            session.add(order)
            session.commit()
            session.refresh(order)
            raise OrderNotCancellableError(
                f"Cannot cancel order with status '{order.status.value}'."
            )

        # --- 1. Call the appropriate QPMN cancel API ---
        # Orders past QPMN review but not yet shipped
        # (SHIPMENT_CANCELLABLE_STATUSES: printready/printed/produced) are
        # cancelled via the shipment-cancel API (§3.4) — from BOTH the OMS
        # and the VFS cancel entry points (TI-88's VFS-only restriction was
        # lifted on request); earlier statuses use order-cancel (§3.3).
        if order.status in SHIPMENT_CANCELLABLE_STATUSES:
            qpmn_result = self.cancel_qpmn_shipment(order)
        else:
            qpmn_result = self.cancel_qpmn_order(order)

        if qpmn_result.get("success"):
            # --- QPMN confirmed cancellation ---
            cancel_msg = "Order status updated to cancelled"
            from_status, level = record_status_change(
                order, OrderStatus.CANCELLED, "order_cancelled", cancel_msg,
            )
            session.add(order)
            session.commit()
            session.refresh(order)
            enqueue_status_change_email(session, order, from_status, OrderStatus.CANCELLED, level, cancel_msg)

            # Notify the other systems once QPMN confirms (QPMN-initiated
            # cancels notify both through the webhook handler instead):
            # - "vfs": notify VFS only — OMS is never informed of a
            #   VFS-initiated cancellation
            # - "oms": always notify OMS; VFS only when OMS_CANCEL_NOTIFY_VFS
            # - None (internal, e.g. content-update recreate): notify BOTH
            #   VFS and OMS only when CONTENT_CANCEL_NOTIFY
            if initiated_by == "vfs":
                notify_vfs_wanted = True
            elif initiated_by == "oms":
                notify_vfs_wanted = settings.OMS_CANCEL_NOTIFY_VFS
            else:
                notify_vfs_wanted = settings.CONTENT_CANCEL_NOTIFY
            # VFS-initiated cancels never inform OMS (comment above /
            # docs/SITEFLOW_ORDER_CREATE_FLOW.md): the CONTENT_CANCEL_NOTIFY
            # clause must not override that.
            notify_oms_wanted = (
                initiated_by != "vfs"
                and (initiated_by == "oms" or settings.CONTENT_CANCEL_NOTIFY)
            )

            if notify_vfs_wanted:
                vfs_outbound_log = WebhookLog(
                    direction=WebhookDirection.OUTBOUND,
                    source="VFS",
                    order_id=order.order_id,
                    source_order_id=order.source_order_id,
                    store_order_id=order.store_order_id,
                    event_status="order_cancelled",
                    payload={
                        "sourceOrderId": order.source_order_id,
                        "status": OrderStatus.CANCELLED.value,
                        "shipments": [],
                    },
                    process_status=WebhookProcessStatus.RECEIVED,
                )
                session.add(vfs_outbound_log)
                session.commit()
                session.refresh(vfs_outbound_log)

                notify_vfs.delay(
                    webhook_log_id=vfs_outbound_log.id,
                    order_id=order.order_id,
                    event_status=OrderStatus.CANCELLED.value,
                    shipments=None,
                )
            else:
                # Flag-gated skip — write a SKIPPED marker so the QPMN
                # order_item_canceled echo (webhook handler) knows this
                # channel was deliberately not notified and must not be
                # back-filled (see _redeliver_cancel_notifications).
                vfs_skip_log = WebhookLog(
                    direction=WebhookDirection.OUTBOUND,
                    source="VFS",
                    order_id=order.order_id,
                    source_order_id=order.source_order_id,
                    store_order_id=order.store_order_id,
                    event_status="order_cancelled",
                    payload={
                        "sourceOrderId": order.source_order_id,
                        "status": OrderStatus.CANCELLED.value,
                        "shipments": [],
                    },
                    process_status=WebhookProcessStatus.SKIPPED,
                    details=(
                        "Cancel notification skipped by policy "
                        f"(initiated_by={initiated_by or 'internal'})"
                    ),
                )
                session.add(vfs_skip_log)
                session.commit()

            if notify_oms_wanted:
                oms_status = OMS_STATUS_MAP[OrderStatus.CANCELLED]
                oms_outbound_log = WebhookLog(
                    direction=WebhookDirection.OUTBOUND,
                    source="OMS",
                    order_id=order.order_id,
                    source_order_id=order.source_order_id,
                    store_order_id=order.store_order_id,
                    event_status="order_cancelled",
                    payload={
                        "orderNo": order.order_id,
                        "status": oms_status,
                        "shipments": [],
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
                    shipments=None,
                )
            else:
                # Same flag-gated skip marker for the OMS channel.
                oms_status = OMS_STATUS_MAP[OrderStatus.CANCELLED]
                oms_skip_log = WebhookLog(
                    direction=WebhookDirection.OUTBOUND,
                    source="OMS",
                    order_id=order.order_id,
                    source_order_id=order.source_order_id,
                    store_order_id=order.store_order_id,
                    event_status="order_cancelled",
                    payload={
                        "orderNo": order.order_id,
                        "status": oms_status,
                        "shipments": [],
                    },
                    process_status=WebhookProcessStatus.SKIPPED,
                    details=(
                        "Cancel notification skipped by policy "
                        f"(initiated_by={initiated_by or 'internal'})"
                    ),
                )
                session.add(oms_skip_log)
                session.commit()

            logger.info("[OrderService] Cancelled order %s", order.order_id)
            return order

        # --- QPMN cancellation failed ---
        error_detail = qpmn_result.get("error", "Unknown error")
        qpmn_status_code = qpmn_result.get("status_code")
        self.append_log(
            order, "qpmn_cancel_failed",
            f"QPMN cancel API failed (HTTP {qpmn_status_code}): {error_detail}.",
            extra={
                "status_code": qpmn_status_code,
                "error": error_detail,
                "response": qpmn_result.get("data"),
            },
        )
        session.add(order)
        session.commit()
        session.refresh(order)

        raise QPMNCancelError(
            f"QPMN cancel API failed (HTTP {qpmn_status_code}): {error_detail}.",
            status_code=qpmn_status_code,
            error=error_detail,
        )

    def return_qpmn_order(
        self,
        order: Order,
        return_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Call the QPMN return API to initiate a return on the QPMN side.

        POST {QPMN_OPEN_API_URL}/orders/{store_order_id}/returns
        Authorization: Basic {store_token}

        OMS's return request body (reason / isFullReturn / return tracking
        info) is translated into QPMN's §3.5 body shape — see
        ``_build_qpmn_return_payload``.

        Returns:
            A dict with keys:
            - ``success``: True only when QPMN returns HTTP 200 with ``success=true``.
            - ``status_code``: HTTP status code from QPMN.
            - ``data``: Response body data (on success).
            - ``error``: Error message (on failure).
        """
        try:
            qpmn_payload = _build_qpmn_return_payload(return_payload or {}, order=order)
        except ValueError as exc:
            logger.warning("[OrderService] Cannot build QPMN return payload for order %s: %s", order.order_id, exc)
            # local_reject: OG's own validation refused the request — no QPMN
            # call was attempted (see return_order's failure branch).
            return {
                "success": False, "status_code": None, "error": str(exc),
                "local_reject": True,
            }

        store_key = client_service.get_store_key_by_id(order.store_id) if order.store_id else None
        if not store_key:
            logger.warning("[OrderService] No store_key for order %s, cannot call QPMN return API", order.order_id)
            _capture_return_alert("NO_STORE_KEY", order.order_id, store_id=order.store_id)
            return {"success": False, "status_code": None, "error": "No store_key configured"}
        _, open_api_base = client_service.get_qpmn_urls(order.store_id)
        api_url = f"{open_api_base}/orders/{order.store_order_id}/returns"
        headers = {
            "Authorization": f"Basic {store_key}",
            "Content-Type": _JSON_CONTENT_TYPE,
        }

        logger.info(
            "[OrderService] Calling QPMN return API for order %s (store_order_id=%s)",
            order.order_id,
            order.store_order_id,
        )

        try:
            with httpx.Client(timeout=30.0, follow_redirects=True) as client:
                response = client.post(api_url, headers=headers, json=qpmn_payload)
        except httpx.TimeoutException:
            logger.error("[OrderService] QPMN return API timeout for order %s", order.order_id)
            _capture_return_alert("TIMEOUT", order.order_id)
            return {"success": False, "status_code": None, "error": "QPMN API timeout"}
        except Exception as exc:
            logger.error("[OrderService] QPMN return API request failed for order %s: %s", order.order_id, exc)
            _capture_return_alert("REQUEST_FAILED", order.order_id, exc=exc)
            return {"success": False, "status_code": None, "error": str(exc)}

        # Non-200 responses are failures
        if response.status_code != 200:
            error_body = None
            try:
                error_body = response.json()
            except Exception:
                error_body = response.text
            logger.warning(
                "[OrderService] QPMN return API returned %s for order %s: %s",
                response.status_code,
                order.order_id,
                error_body,
            )
            _capture_return_alert("REJECTED_HTTP", order.order_id, status_code=response.status_code, error_body=error_body)
            return {
                "success": False,
                "status_code": response.status_code,
                "error": error_body,
            }

        body = response.json()
        if not body.get("success"):
            logger.warning(
                "[OrderService] QPMN return API returned success=false for order %s: %s",
                order.order_id,
                body,
            )
            _capture_return_alert("REJECTED_SUCCESS_FALSE", order.order_id, body=body)
            return {
                "success": False,
                "status_code": 200,
                "error": body,
            }

        logger.info("[OrderService] QPMN return API succeeded for order %s", order.order_id)
        return {
            "success": True,
            "status_code": 200,
            "data": body.get("data"),
        }

    def return_order(
        self,
        session: Session,
        order: Order,
        return_payload: Dict[str, Any],
    ) -> Order:
        """
        Initiate a return on an existing SHIPPED order (OMS return API).

        Calls the QPMN return API first. Only when QPMN returns HTTP 200 with
        ``success=true`` does the local order status change to RETURNING;
        otherwise the order stays SHIPPED. All results (request, response,
        success/failure) are appended to ``order.logs``. On success the
        RETURNING status is pushed to OMS only as an outbound notification
        (AIO QP-TC-698: OMS expects the async status event even though it
        initiated the return). VFS is never notified of RETURNING /
        RETURN_COMPLETED — same rule as the QPMN webhook handler.

        Raises:
            OrderNotReturnableError: If the order is not in SHIPPED status
                (HTTP 409).
            QPMNReturnError: If the QPMN return API call fails (HTTP 404).
        """
        if order.status != OrderStatus.SHIPPED:
            self.append_log(
                order, "return_rejected",
                f"Cannot return order with status '{order.status.value}' (only shipped orders can be returned).",
            )
            session.add(order)
            session.commit()
            session.refresh(order)
            raise OrderNotReturnableError(
                f"Cannot return order with status '{order.status.value}'. Only shipped orders can be returned."
            )

        # --- 1. Call QPMN return API ---
        qpmn_result = self.return_qpmn_order(order, return_payload=return_payload)

        if qpmn_result.get("success"):
            # --- QPMN accepted the return ---
            return_msg = "Order return requested by OMS"
            from_status, level = record_status_change(
                order, OrderStatus.RETURNING, "order_return_requested", return_msg,
                extra={"return_request": return_payload},
            )
            session.add(order)
            session.commit()
            session.refresh(order)
            enqueue_status_change_email(session, order, from_status, OrderStatus.RETURNING, level, return_msg)

            # Notify OMS only of the returning transition (AIO QP-TC-698: OMS
            # expects the async status event even though it initiated the
            # return). VFS is never notified of RETURNING/RETURN_COMPLETED —
            # same rule as the QPMN webhook handler (app/api/webhooks.py).
            oms_status = OMS_STATUS_MAP[OrderStatus.RETURNING]
            oms_outbound_log = WebhookLog(
                direction=WebhookDirection.OUTBOUND,
                source="OMS",
                order_id=order.order_id,
                source_order_id=order.source_order_id,
                store_order_id=order.store_order_id,
                event_status="order_returning",
                payload={"orderNo": order.order_id, "status": oms_status, "shipments": []},
                process_status=WebhookProcessStatus.RECEIVED,
            )
            session.add(oms_outbound_log)
            session.commit()
            session.refresh(oms_outbound_log)
            notify_oms.delay(
                webhook_log_id=oms_outbound_log.id,
                order_id=order.order_id,
                event_status=oms_status,
                shipments=None,
            )

            # --- 2. Cancel the base card's parallel cards ---
            # Full AND partial returns both cancel every active parallel
            # card (they ship in the base card's package). Non-blocking:
            # cancel_parallel_cards_of_base swallows per-card failures
            # into logs + Sentry alerts, and the OMS endpoint's idempotent
            # branch re-triggers it on retried return requests.
            try:
                self.cancel_parallel_cards_of_base(session, order)
            except Exception as exc:
                logger.error(
                    "[OrderService] Parallel card cancel failed for base card "
                    "return %s: %s",
                    order.order_id, exc,
                )
                _capture_return_alert(
                    "PARALLEL_CARD_CANCEL_FAILED", order.order_id,
                    base_source_order_id=order.source_order_id,
                    error=str(exc),
                )

            logger.info("[OrderService] Return requested for order %s", order.order_id)
            return order

        # --- Return rejected / QPMN return failed ---
        error_detail = qpmn_result.get("error", "Unknown error")
        qpmn_status_code = qpmn_result.get("status_code")
        if qpmn_result.get("local_reject"):
            # OG's own validation refused the request (unknown SKU,
            # quantity over the ordered amount, unmappable item ids) —
            # nothing was sent to QPMN, so the wording must not suggest a
            # "QPMN return API" failure.
            summary = f"Return request rejected: {error_detail}."
            log_action = "return_rejected"
        else:
            summary = f"QPMN return API failed (HTTP {qpmn_status_code}): {error_detail}."
            log_action = "qpmn_return_failed"
        self.append_log(
            order, log_action, summary,
            extra={
                "status_code": qpmn_status_code,
                "error": error_detail,
                "response": qpmn_result.get("data"),
            },
        )
        session.add(order)
        session.commit()
        session.refresh(order)

        raise QPMNReturnError(
            summary,
            status_code=qpmn_status_code,
            error=error_detail,
        )

    def refund_order(
        self,
        session: Session,
        order: Order,
        refund_data: Optional[Dict[str, Any]] = None,
        initiated_by: Optional[str] = None,
    ) -> Tuple[Order, int]:
        """
        Mark an order refunded via the platform refund API.

        Internal management action — no QPMN call, no OMS/VFS postback: the
        refund originates on the platform/OMS side (they initiated it), and
        QPMN has no refund event vocabulary. The transition only:

        1. stores the free-form refund JSON on ``order.refund`` (frontend
           data plus gateway audit fields ``applied_by`` / ``applied_at``);
        2. moves the order to the terminal REFUNDED status
           (``record_status_change`` → level-tagged log entry + the standard
           level email);
        3. sends the return_rework group a "parallel card of a refunded
           base card" alert email for every active parallel card — the
           after-sales team must then contact Topps Now customer service
           to confirm whether the parallel card's shipment should be
           stopped (the email carries a Cancel Shipment button linking to
           the parallel card's order page; the actual cancel is confirmed
           manually via the platform cancel API). Per-card failures are
           logged + captured to Sentry without blocking the refund.

        Returns ``(order, parallel_cards_alerted)``.

        Raises:
            OrderNotRefundableError: If the order status is not SHIPPED /
                RETURNING / RETURN_COMPLETED, or it is already REFUNDED
                (HTTP 409).
        """
        if order.status not in REFUNDABLE_STATUSES:
            self.append_log(
                order, "refund_rejected",
                f"Cannot refund order with status '{order.status.value}' "
                f"(only shipped/returning/returncompleted orders can be refunded).",
            )
            session.add(order)
            session.commit()
            session.refresh(order)
            raise OrderNotRefundableError(
                f"Cannot refund order with status '{order.status.value}'. "
                f"Only shipped, returning or returncompleted orders can be refunded."
            )

        refund_record = dict(refund_data or {})
        refund_record.setdefault("applied_by", initiated_by or "platform_api")
        refund_record.setdefault(
            "applied_at", datetime.now(timezone.utc).isoformat(),
        )
        order.refund = refund_record

        refund_msg = "Order refunded via the platform refund API"
        from_status, level = record_status_change(
            order, OrderStatus.REFUNDED, "order_refunded", refund_msg,
            extra={"refund": refund_record},
        )
        session.add(order)
        session.commit()
        session.refresh(order)
        enqueue_status_change_email(
            session, order, from_status, OrderStatus.REFUNDED, level, refund_msg,
        )

        # Alert the return_rework group for every active parallel card: the
        # physical cards ship with the refunded base card, so someone must
        # decide whether to stop the shipment. Non-blocking — a failed
        # alert never rolls back the refund itself.
        alerted = 0
        try:
            parallel_cards = self.find_parallel_cards_for_base(
                session, order.source_order_id, store_id=order.store_id,
            )
        except Exception as exc:
            parallel_cards = []
            logger.error(
                "[OrderService] Parallel card lookup failed for refunded order "
                "%s: %s",
                order.order_id, exc,
            )
            _capture_return_alert(
                "PARALLEL_CARD_CANCEL_FAILED", order.order_id,
                base_source_order_id=order.source_order_id,
                error=str(exc),
            )
        for card in parallel_cards:
            try:
                if enqueue_parallel_card_refund_email(session, card, order):
                    alerted += 1
            except Exception as exc:
                logger.error(
                    "[OrderService] Parallel card refund alert failed for "
                    "card %s of refunded order %s: %s",
                    card.order_id, order.order_id, exc,
                )
                _capture_return_alert(
                    "PARALLEL_CARD_CANCEL_FAILED", card.order_id,
                    base_source_order_id=order.source_order_id,
                    error=str(exc),
                )

        logger.info(
            "[OrderService] Order %s refunded by %s (%s parallel card(s) alerted)",
            order.order_id, refund_record.get("applied_by"), alerted,
        )
        return order, alerted

    def cancel_parallel_cards_of_base(
        self,
        session: Session,
        base_order: Order,
        trigger: str = "return",
    ) -> List[Order]:
        """
        Cancel the base card's active parallel cards.

        Two triggers share this path — a base card whose return request was
        accepted by QPMN (``trigger="return"``, from ``return_order``) and a
        base card whose cancellation was confirmed by QPMN
        (``trigger="cancel"``, from the OMS/VFS cancel endpoints). In both
        cases the parallel cards ride the same physical package, so every
        not-yet-shipped active parallel card is closed out:

        * cards past shipping (SHIPPED / RETURNING / RETURN_COMPLETED) are
          skipped with a Sentry alert for manual handling — QPMN's cancel
          APIs only cover pre-shipping orders;
        * cards already CANCELLED are excluded by the lookup (idempotent
          re-trigger from the OMS return endpoint's early-return branch and
          the webhook's order_item_received auto-cancel);
        * anything earlier goes through the QPMN order-cancel (§3.3) or
          shipment-cancel (§3.4) API, mirroring ``cancel_order`` — but
          deliberately NOT via ``cancel_order`` itself: no VFS/OMS postback
          is sent and no level-based email is dispatched; only the
          ``return_rework`` notification group is emailed
          (``enqueue_return_rework_category_email``).

        Late-arriving parallel cards (created after the base entered the
        return flow / was cancelled) are still caught by the webhook's
        order_item_received auto-cancel (app/api/webhooks.py).

        Failures never propagate: each card is handled independently, with
        its failure recorded in ``order.logs`` plus a Sentry alert, and the
        base card's own flow stays untouched.

        Returns the parallel cards that were transitioned to CANCELLED.
        """
        if trigger not in ("return", "cancel"):
            raise ValueError(f"Unknown parallel-card cancel trigger: {trigger!r}")
        if trigger == "cancel":
            cancel_action = "parallel_card_cancelled_for_base_cancel"
            cause = f"base card {base_order.source_order_id} was cancelled."
        else:
            cancel_action = "parallel_card_cancelled_for_return"
            cause = f"base card {base_order.source_order_id} received a return request."

        parallel_cards = self.find_parallel_cards_for_base(
            session, base_order.source_order_id, store_id=base_order.store_id,
        )
        cancelled: List[Order] = []
        for card in parallel_cards:
            if card.status in NON_CANCELLABLE_STATUSES:
                # Past shipping (CANCELLED was already excluded by the
                # lookup) — QPMN cannot cancel it; flag for manual handling.
                self.append_log(
                    card, "parallel_card_cancel_skipped",
                    f"Parallel card cannot be cancelled for base card "
                    f"{base_order.source_order_id}: status '{card.status.value}' "
                    f"is past shipping.",
                )
                session.add(card)
                session.commit()
                session.refresh(card)
                _capture_return_alert(
                    "PARALLEL_CARD_SKIP_SHIPPED", card.order_id,
                    base_source_order_id=base_order.source_order_id,
                    status=card.status.value,
                )
                continue

            # --- 1. Call the appropriate QPMN cancel API (as in cancel_order) ---
            if card.status in SHIPMENT_CANCELLABLE_STATUSES:
                qpmn_result = self.cancel_qpmn_shipment(card)
            else:
                qpmn_result = self.cancel_qpmn_order(card)

            if qpmn_result.get("success"):
                # --- QPMN confirmed cancellation ---
                cancel_msg = f"Parallel card cancelled: {cause}"
                from_status, level = record_status_change(
                    card, OrderStatus.CANCELLED,
                    cancel_action, cancel_msg,
                    extra={"base_order_id": base_order.order_id},
                )
                session.add(card)
                session.commit()
                session.refresh(card)
                # Notify the return_rework group only — no VFS/OMS postback,
                # no level-based email (see enqueue_return_rework_category_email).
                enqueue_return_rework_category_email(
                    session, card, from_status, OrderStatus.CANCELLED,
                    level, cancel_msg,
                )
                cancelled.append(card)
                logger.info(
                    "[OrderService] Parallel card %s cancelled for base card %s (trigger=%s)",
                    card.order_id, base_order.source_order_id, trigger,
                )
            else:
                # --- QPMN cancel failed: non-blocking for the base flow ---
                error_detail = qpmn_result.get("error", "Unknown error")
                self.append_log(
                    card, "parallel_card_cancel_failed",
                    f"Parallel card cancel failed for base card "
                    f"{base_order.source_order_id}: {error_detail}.",
                    extra={
                        "status_code": qpmn_result.get("status_code"),
                        "error": error_detail,
                        "response": qpmn_result.get("data"),
                    },
                )
                session.add(card)
                session.commit()
                session.refresh(card)
                _capture_return_alert(
                    "PARALLEL_CARD_CANCEL_FAILED", card.order_id,
                    base_source_order_id=base_order.source_order_id,
                    error=error_detail,
                )
        return cancelled

    # ------------------------------------------------------------------
    # Address sync (OMS fetch → compare → QPMN update)
    # ------------------------------------------------------------------

    _ADDRESS_COMPARE_FIELDS = (
        "country", "state", "city", "address1", "address2",
        "postcode", "first_name", "last_name",
        "phone", "mobile", "email", "company",
    )

    @staticmethod
    def _address_signature(addr: Optional[Address]) -> Optional[tuple]:
        """Build a hashable signature from an Address for comparison."""
        if addr is None:
            return None
        return tuple(
            (getattr(addr, f) or "") for f in OrderService._ADDRESS_COMPARE_FIELDS
        )

    def sync_order_address(self, session: Session, order: Order) -> Dict[str, Any]:
        """
        Fetch the latest delivery address from OMS, compare it with the
        stored address, and—if it changed—call the QPMN update-address API.

        Returns a result dict:
        ::
            {
              "address_changed": bool,
              "qpmn_updated": Optional[bool],   # None = skipped (no store_order_id)
              "qpmn_result": Optional[dict],
            }
        """
        from app.services.oms import oms_service

        result: Dict[str, Any] = {
            "address_changed": False,
            "qpmn_updated": None,
            "qpmn_result": None,
        }

        # 0. Snapshot the order's CURRENT delivery address (the UUID-keyed
        #    row the payload builders and QPMN last saw) before anything
        #    below mutates address rows — used by the DEBUG before/after log.
        before_delivery = None
        if settings.DEBUG:
            before_delivery = session.exec(
                select(Address).where(
                    (Address.order_id == order.order_id)
                    & (Address.type == AddressType.DELIVERY)
                ).order_by(Address.id.desc())  # type: ignore[union-attr]
            ).first()

        # 1. Fetch latest addresses from OMS. Rows land under the orderNo
        #    (the bare OMS order number, prefix stripped — see
        #    oms_order_no) — NOT the order's internal order_id — so the
        #    payload builders cannot see them yet.
        oms_fetch_key = oms_order_no(order.source_order_id)
        oms_result = oms_service.fetch_order_addresses(
            oms_fetch_key, session, store_id=order.store_id
        )
        new_delivery = oms_result.get("delivery")

        # 1b. Attach the OMS result onto the order (internal-id-keyed rows),
        #     replacing whatever was attached before — same convention as the
        #     validate-time fetch (tasks.orders._attach_addresses_to_order).
        #     Without this the QPMN update below would echo the OLD address.
        if new_delivery:
            attached = _attach_addresses_to_order(session, order, oms_result)
            new_delivery = attached.get("delivery") or new_delivery

        # 2. The order's now-current delivery address — equals new_delivery
        #    whenever the attach above ran.
        latest_delivery = session.exec(
            select(Address).where(
                (Address.order_id == order.order_id)
                & (Address.type == AddressType.DELIVERY)
            ).order_by(Address.id.desc())  # type: ignore[union-attr]
        ).first()

        # We cannot compare with the "before" state because OMS already
        # overwrote the DB.  Instead, compare the OMS-returned address with
        # the order_data shipments address (the original submitted address).
        # If OMS returned something and it differs from order_data, it changed.
        old_delivery = self._get_order_data_delivery_address(order)

        # DEBUG-only before/after comparison: before = the address the order
        # carried on entry (DB snapshot taken above), after = what OMS just
        # returned. The actual change detection below uses _address_signature
        # against the order_data shipments address; this log only makes the
        # field-level diff visible while debugging.
        if settings.DEBUG:
            old_map = {
                f: (getattr(before_delivery, f, None) or None)
                for f in self._ADDRESS_COMPARE_FIELDS
            } if before_delivery else None
            new_map = {
                f: (getattr(new_delivery, f, None) or None)
                for f in self._ADDRESS_COMPARE_FIELDS
            } if new_delivery else None
            diff = {
                f: {"before": old_map[f], "after": new_map[f]}
                for f in self._ADDRESS_COMPARE_FIELDS
                if (old_map or {}).get(f) != (new_map or {}).get(f)
            } if old_map or new_map else {}
            logger.info(
                "[OrderService][DEBUG] Address before/after for order %s "
                "(before = stored DB address, after = OMS):\n"
                "  before: %s\n  after:  %s\n  changed fields: %s",
                order.order_id, old_map, new_map, diff or "none",
            )

        if new_delivery and self._address_signature(new_delivery) != self._address_signature(old_delivery):
            result["address_changed"] = True
            logger.info("[OrderService] Address changed for order %s", order.order_id)

            # 3. If the order has been pushed to QPMN, update the address there
            if order.store_order_id:
                qpmn_result = self.update_qpmn_address(session, order, latest_delivery or new_delivery)
                result["qpmn_result"] = qpmn_result
                result["qpmn_updated"] = qpmn_result.get("success", False)

                if not qpmn_result.get("success"):
                    # Write detailed failure info to order logs
                    self.append_log(
                        order, "qpmn_address_update_failed",
                        f"QPMN address update failed (HTTP {qpmn_result.get('status_code')}): "
                        f"{qpmn_result.get('error')}.",
                        extra={
                            "status_code": qpmn_result.get("status_code"),
                            "error": qpmn_result.get("error"),
                        },
                    )
                    session.add(order)
                    session.commit()
                    session.refresh(order)
                else:
                    # Write success info to order logs
                    self.append_log(
                        order, "qpmn_address_update_succeeded",
                        f"QPMN address update succeeded (HTTP {qpmn_result.get('status_code', 200)}): "
                        f"store_order_id={order.store_order_id}.",
                        extra={"status_code": qpmn_result.get("status_code", 200)},
                    )
                    session.add(order)
                    session.commit()
                    session.refresh(order)
            else:
                logger.info(
                    "[OrderService] Order %s has no store_order_id, skipping QPMN address update",
                    order.order_id,
                )
        else:
            # Address unchanged — content may have changed
            logger.info("[OrderService] Address unchanged for order %s", order.order_id)

        return result

    @staticmethod
    def _get_order_data_delivery_address(order: Order) -> Optional[Address]:
        """Extract the delivery address from the order's stored order_data JSON."""
        order_data = order.order_data or {}
        shipments = order_data.get("shipments") or []
        if not shipments:
            return None
        ship_to = shipments[0].get("shipTo")
        if not ship_to:
            return None
        # Map shipTo fields → Address model fields
        name = ship_to.get("name", "")
        parts = name.split(" ", 1) if name else ["", ""]
        return Address(
            country=ship_to.get("isoCountry"),
            state=ship_to.get("state"),
            city=ship_to.get("town"),
            address1=ship_to.get("address1"),
            address2=ship_to.get("address2"),
            postcode=ship_to.get("postcode"),
            first_name=parts[0] if parts[0] else None,
            last_name=parts[1] if len(parts) > 1 and parts[1] else None,
            phone=ship_to.get("phone"),
            email=ship_to.get("email"),
            company=ship_to.get("companyName"),
            order_id=order.order_id,
            type=AddressType.DELIVERY,
        )

    def update_qpmn_address(self, session: Session, order: Order, addr: Address) -> Dict[str, Any]:
        """
        Call QPMN Open API to update the delivery address for an order.

        PUT {QPMN_OPEN_API_URL}/orders/{store_order_id}/deliveryAddress
        Authorization: Basic {store_key}
        """
        if not order.store_order_id:
            return {"success": False, "error": "No store_order_id"}

        store_key = client_service.get_store_key_by_id(order.store_id) if order.store_id else None
        if not store_key:
            logger.warning("[OrderService] No store_key for order %s", order.order_id)
            return {"success": False, "error": "No store_key configured"}

        _, open_api_base = client_service.get_qpmn_urls(order.store_id)
        api_url = (
            f"{open_api_base}/orders"
            f"/{order.store_order_id}/deliveryAddress"
        )
        headers = {
            "Authorization": f"Basic {store_key}",
            "Content-Type": _JSON_CONTENT_TYPE,
        }
        # Country is not allowed to update in QPMN platform
        payload = {
            "state": addr.state or "",
            "city": addr.city or "",
            "address_1": addr.address1 or "",
            "address_2": addr.address2 or "",
            "postCode": addr.postcode or "",
            "firstName": addr.first_name or "",
            "lastName": addr.last_name or "",
            "phone": addr.phone or "",
            "mobile": addr.mobile or "",
            "email": addr.email or "",
        }
        # stateCode uses the same address_mapping lookup as order creation
        state_code = get_state_code(session, addr.state)
        if state_code:
            payload["stateCode"] = state_code

        logger.info(
            "[OrderService] Calling QPMN update-address API for order %s (store_order_id=%s)",
            order.order_id,
            order.store_order_id,
        )

        try:
            with httpx.Client(timeout=30.0, follow_redirects=True) as client:
                response = client.put(api_url, headers=headers, json=payload)
        except httpx.TimeoutException:
            logger.error("[OrderService] QPMN update-address timeout for order %s", order.order_id)
            return {"success": False, "error": "QPMN API timeout"}
        except Exception as exc:
            logger.error("[OrderService] QPMN update-address failed for order %s: %s", order.order_id, exc)
            return {"success": False, "error": str(exc)}

        if response.status_code != 200:
            error_body = None
            try:
                error_body = response.json()
            except Exception:
                error_body = response.text
            logger.warning(
                "[OrderService] QPMN update-address returned %s for order %s: %s",
                response.status_code,
                order.order_id,
                error_body,
            )
            return {
                "success": False,
                "status_code": response.status_code,
                "error": error_body,
            }

        body = response.json()
        if not body.get("success"):
            logger.warning(
                "[OrderService] QPMN update-address returned success=false for order %s: %s",
                order.order_id,
                body,
            )
            return {"success": False, "status_code": 200, "error": body}

        logger.info("[OrderService] QPMN update-address succeeded for order %s", order.order_id)
        return {"success": True, "status_code": 200, "data": body.get("data")}

    # ------------------------------------------------------------------
    # Order push payload builders (legacy & open API)
    # ------------------------------------------------------------------

    def qpmn_external_order_number(self, session: Session, order: Order) -> str:
        """Return the QPMN-facing unique order number for *order*.

        QPMN enforces uniqueness on externalOrderNumber across ALL orders,
        including cancelled ones, while the gateway reuses the same local
        source_order_id when an artwork update cancels and recreates an
        order. Orders with ``version > 1`` carry a ``-vN`` suffix; first
        submissions keep the bare source_order_id — unless another order
        has already claimed that bare number at QPMN: a same-store sibling
        with a ``store_order_id`` reached QPMN (cancelled and soft-deleted
        siblings included — QPMN never frees numbers), e.g. a rework order
        reusing its parent's source_order_id. The order is then
        re-versioned to the next free slot (mirroring create_order's
        auto-versioning) so its number gets the ``-vN`` suffix and later
        re-submissions stack on top instead of colliding.
        """
        if order.version and order.version > 1:
            return f"{order.source_order_id}-v{order.version}"
        claimed_query = select(func.max(Order.version)).where(
            Order.source_order_id == order.source_order_id,
            Order.order_id != order.order_id,
            Order.store_order_id.is_not(None),
        )
        if order.store_id:
            claimed_query = claimed_query.where(Order.store_id == order.store_id)
        claimed_max = session.exec(claimed_query).first() or 0
        if claimed_max >= 1:
            order.version = max(claimed_max, order.version or 1) + 1
            session.add(order)
            session.commit()
            logger.info(
                "[OrderService] QPMN order number '%s' already claimed by another "
                "order; re-versioned order %s to %s (number '%s-v%s')",
                order.source_order_id, order.order_id, order.version,
                order.source_order_id, order.version,
            )
            return f"{order.source_order_id}-v{order.version}"
        return order.source_order_id

    def resolve_order_api_version(
        self,
        session: Session,
        order_id: str,
    ) -> str:
        """
        Resolve which QPMN create-order API ("open" | "legacy") the order
        pushes through, from its items' SKUs' ``api_version``.

        All items must resolve to SKUs on the SAME api_version — a mixed
        order could not be represented in one create-order request, so it
        raises ValueError (the push task marks the order FAILED with the
        message). Orders without resolvable SKUs default to "open".
        """
        order = session.exec(select(Order).where(Order.order_id == order_id)).first()
        if not order:
            raise ValueError(f"Order: [{order_id}] not found")

        order_data = order.order_data or {}
        versions: set = set()
        for item in order_data.get("items", []):
            sku_ref = item.get("sku")
            if not sku_ref:
                continue
            # Mirror _prepare_order_and_skus: parallel-card items resolve
            # via the "-PARALLEL"-suffixed ref first so the api_version
            # check sees the SKU the payload builder will actually use.
            if order.type == OrderType.PARALLEL_CARD:
                sku = find_parallel_card_sku(session, sku_ref, store_id=order.store_id)
            else:
                sku = find_sku_by_ref(
                    session, sku_ref, active_only=False, match_internal_id=True,
                    store_id=order.store_id,
                )
            if sku:
                versions.add(sku.api_version or "open")

        if len(versions) > 1:
            raise ValueError(
                f"Order {order_id}: items resolve to mixed SKU api_versions "
                f"({sorted(versions)}) — all items must use the same QPMN API"
            )
        return versions.pop() if versions else "open"

    def build_push_payload(
        self,
        session: Session,
        order_id: str,
    ) -> Tuple[Dict[str, Any], str]:
        """
        Dispatch to the correct payload builder based on the order's SKUs'
        ``api_version``.

        Returns:
            (payload, api_version) — the payload dict ready for the
            corresponding QPMN create-order API and the version the caller
            must use when picking the endpoint URL.
        """
        api_version = self.resolve_order_api_version(session, order_id)
        if api_version == "open":
            logger.info("[OrderService] Building Open API payload for order %s", order_id)
            return self._build_open_api_payload(session, order_id), "open"
        logger.info("[OrderService] Building legacy API payload for order %s", order_id)
        return self._build_legacy_payload(session, order_id), "legacy"

    def _prepare_order_and_skus(
        self,
        session: Session,
        order_id: str,
    ) -> Tuple[Order, List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Shared helper: load order, iterate items, inject design file URLs
        into both customize structures (legacy ``designs`` pageContentDesigns
        images and Open API ``designData`` effectImages imageUrls).

        Returns:
            (order, line_item_contexts, addresses) where line_item_contexts
            is a list of dicts with keys: ``item``, ``sku``, ``files``,
            ``properties``, ``customize_project``.
        """
        order = session.exec(select(Order).where(Order.order_id == order_id)).first()
        if not order:
            raise ValueError(f"Order: [{order_id}] not found")

        files_dict = order.files or {}
        order_data = order.order_data or {}
        contexts: List[Dict[str, Any]] = []

        for item_index, item in enumerate(order_data.get("items", [])):
            sku_ref = item.get("sku")
            if not sku_ref:
                continue

            # New orders carry the third-party platform SKU (source_sku,
            # a regex pattern) in items[].sku; legacy orders carry the
            # internal sku_id. Resolve either way — QPMN payloads always use
            # the resolved sku.sku_id. Scoped to the order's store so a
            # catch-all pattern (e.g. ".*") on another store's SKU can
            # never capture this order's items.
            # Parallel-card items first try the "-PARALLEL"-suffixed ref so
            # stores can route them to a dedicated product, falling back to
            # the plain ref (find_parallel_card_sku).
            if order.type == OrderType.PARALLEL_CARD:
                sku = find_parallel_card_sku(session, sku_ref, store_id=order.store_id)
            else:
                sku = find_sku_by_ref(
                    session, sku_ref, active_only=False, match_internal_id=True,
                    store_id=order.store_id,
                )
            if not sku:
                raise ValueError(f"SKU: [{sku_ref}] not found")
            sku_id = sku.sku_id

            properties = sku.properties or {}
            # The design source follows the SKU's own data, NOT its
            # api_version (that field only picks the create-order payload
            # builder; a store can mix both SKU shapes). Selection is
            # by CONTENT, not by field nullness: a placeholder
            # product_design_data ({} or empty designData) must not shadow a
            # fully-populated legacy customize_project — prefer whichever
            # structure actually carries designs, so the legacy builder
            # finds "designs" and the open builder's converter produces a
            # real designData.
            #
            # Deep-copied per line item: two items resolving to the same SKU
            # share one SQLModel instance (SQLAlchemy identity map), so
            # writing this item's file URLs straight into
            # sku.product_design_data would leak into the next item's payload
            # and both cards would print the same artwork.
            pdd = sku.product_design_data
            cp = sku.customize_project
            if isinstance(pdd, dict) and pdd.get("designData"):
                customize_project = copy.deepcopy(pdd)
            elif isinstance(cp, dict) and cp.get("designs"):
                customize_project = copy.deepcopy(cp)
            elif pdd is not None:
                customize_project = copy.deepcopy(pdd)
            else:
                customize_project = copy.deepcopy(cp or {})
            # Legacy "designs" injection list — Open API dicts simply have no
            # "designs" key, so the legacy injection loop below is a no-op
            # for them.
            designs = customize_project.get("designs", [])
            
            # order.files key: items[].sourceItemId (externalId) first, then
            # the historical {resolved_sku_id}-{item_index} composite — the
            # writer and this reader both go through the same helper.
            files = resolve_design_files(files_dict, item, sku_id, item_index)

            # Brand label produced by the packing-documents step for this
            # item (order.files "label-{item_index}"), if any. Labelled
            # products (e.g. Topps slide SKUs) carry the label as the LAST
            # design/view: it consumes the label URL instead of an uploaded
            # design file — mirrored for both structures below.
            label_files = files_dict.get(f"label-{item_index}") or []
            label_url = label_files[0].get("url") if label_files else None

            # Inject uploaded file URLs into pageContentDesigns images (legacy structure).
            # One uploaded file per content design in order; when a label
            # exists the LAST design is the label placeholder and takes the
            # label URL without consuming an uploaded-file slot.
            content_designs: List[Dict[str, Any]] = designs
            label_design: Optional[Dict[str, Any]] = None
            if label_url and designs:
                content_designs, label_design = designs[:-1], designs[-1]
            for index, design in enumerate(content_designs):
                file_obj = files[index] if index < len(files) else None
                if not file_obj:
                    raise ValueError(f"SKU: [{sku_id}] design file not found")
                file_url = file_obj.get("url", None)
                if not file_url:
                    raise ValueError(f"SKU: [{sku_id}] design file not found")
                page_content_designs = design.get("pageContentDesigns", [])
                for pcd in page_content_designs:
                    if "image" in pcd:
                        pcd["image"] = file_url
                design["pageContentDesigns"] = page_content_designs
            if label_design is not None:
                page_content_designs = label_design.get("pageContentDesigns", [])
                for pcd in page_content_designs:
                    if "image" in pcd:
                        pcd["image"] = label_url
                label_design["pageContentDesigns"] = page_content_designs

            # Inject uploaded file URLs into effectImages imageUrls (Open API structure):
            # designData[].views[].designs[].effectImages[].imageUrl. One file per
            # view that carries effectImages, in order; views without designs
            # (template-only materials) consume no file. When the packing-
            # documents step produced a label for this item (order.files
            # "label-{item_index}"), the LAST effect view is the label
            # placeholder: it consumes no uploaded design file and its
            # effectImages get the label URL instead.
            design_data = customize_project.get("designData", [])
            effect_views = [
                view
                for material in design_data
                for view in material.get("views", [])
                if any(d.get("effectImages") for d in (view.get("designs") or []))
            ]
            design_views = effect_views[:-1] if label_url else effect_views
            if len(files) < len(design_views):
                raise ValueError(f"SKU: [{sku_id}] design file not found")
            for view, file_obj in zip(design_views, files):
                file_url = file_obj.get("url")
                if not file_url:
                    raise ValueError(f"SKU: [{sku_id}] design file URL not found")
                for d in view.get("designs") or []:
                    for effect_image in d.get("effectImages", []):
                        effect_image["imageUrl"] = file_url
            if label_url and effect_views:
                for d in effect_views[-1].get("designs") or []:
                    for effect_image in d.get("effectImages", []):
                        effect_image["imageUrl"] = label_url

            contexts.append({
                "item": item,
                "sku": sku,
                "files": files,
                "properties": properties,
                # Deep-copied like customize_project: same identity-map
                # sharing applies, and the legacy builder forwards it to the
                # line item verbatim.
                "attribute_values": copy.deepcopy(sku.attribute_values),
                "customize_project": customize_project,
            })

        # Query addresses for this order
        delivery_address = session.exec(
            select(Address).where(
                Address.order_id == order_id,
                Address.type == AddressType.DELIVERY,
            )
        ).first()
        billing_address = session.exec(
            select(Address).where(
                Address.order_id == order_id,
                Address.type == AddressType.BILLING,
            )
        ).first()
        if not delivery_address:
            raise ValueError(f"Order: [{order_id}] delivery address not found")
        if not billing_address:
            billing_address = delivery_address

        addresses = [delivery_address, billing_address]
        return order, contexts, addresses

    def _build_legacy_payload(
        self,
        session: Session,
        order_id: str,
    ) -> Dict[str, Any]:
        """
        Build payload for the legacy create-order API.

        POST {QPMN_API_URL}/store/orders
        Uses: thirdOrderId, thirdOrderNumber, qty, customizeProject, etc.
        """
        order, contexts, addresses = self._prepare_order_and_skus(session, order_id)
        delivery_address, billing_address = addresses

        line_items: List[Dict[str, Any]] = []
        for idx, ctx in enumerate(contexts, start=1):
            item = ctx["item"]
            sku = ctx["sku"]
            files = ctx["files"]
            properties = ctx["properties"]
            customize_project = ctx["customize_project"]

            # The legacy payload carries only the SKU's own legacy
            # customize_project — the Open structure (product_design_data)
            # is never converted into legacy designs. When the SKU carries
            # no legacy designs (empty list or NULL customize_project),
            # customizeProject ships with the empty designs as-is: QPMN
            # produces from the product's own template and no fabricated
            # designs are added to the payload.
            if "designs" not in customize_project:
                customize_project = copy.deepcopy(sku.customize_project or {})

            # Generate comparisonThumbnail from first file
            first_file_obj = files[0] if files else None
            if first_file_obj:
                first_file_url = first_file_obj.get("url", "")
                thumbnail_url = self._get_order_thumbnail(first_file_url)
                if thumbnail_url:
                    customize_project["comparisonThumbnail"] = thumbnail_url

            line_item = {
                # Third-party order-item id (VFS orderData.items[].sourceItemId)
                # — mirrors the Open API builder's externalId contract; falls
                # back to the internal sku_id for orders submitted without
                # sourceItemId (pre-change wire format).
                "thirdOrderItemId": item.get("sourceItemId") or sku.sku_id,
                "qty": item.get("quantity", 1),
                "unitPrice": sku.unit_price or 0,
                "storeProductId": sku.sku_id,
                # Same JSON metafield the Open API builder carries: sku
                # prefers the item description and falls back to the item
                # sku; productName comes from the item's extraData
                # (placeholder "Not provided by VFS" when missing).
                "metadata": {
                    "sku": item.get("description") or item.get("sku") or "",
                    "productName": self._extract_product_name(item),
                },
                "properties": properties,
                "customizeProject": customize_project,
            }
            # Legacy API attributeValues (SKU attribute pairs synced from
            # QPMN sample data) — omitted when the SKU carries none, keeping
            # the wire format unchanged for older SKUs.
            attribute_values = ctx.get("attribute_values")
            if attribute_values:
                line_item["attributeValues"] = attribute_values
                # QPMN deck products: when the SKU carries a Size_of_deck
                # attribute (P_Size_of_deck or the lowercase Topps_size_of_deck
                # variant), the ordered quantity moves into that attribute's
                # value and the line item qty collapses to 1 — one package
                # holding N decks. Order totals keep pricing at the ordered
                # quantity (see below).
                size_attr = _find_size_of_deck_attr(attribute_values)
                # Per-deck card count for the packaging calc, read BEFORE
                # the folding overwrite below replaces the synced per-deck
                # value (e.g. 26) with the ordered deck count.
                deck_size: Optional[int] = None
                if size_attr is not None:
                    try:
                        deck_size = int(str(size_attr.get("value") or 0))
                    except (TypeError, ValueError):
                        deck_size = None
                    size_attr["value"] = item.get("quantity", 1)
                    line_item["qty"] = 1
                # Topps packaging: assign the slider-box selection from the
                # TOTAL card count — quantity x per-deck size for deck
                # products (Size_of_deck), plain quantity otherwise. Greedy
                # packing: full mediums (25 each), an 11-24 remainder adds
                # one more medium, a 1-10 remainder adds a small box. The
                # value lists the box types used (see _find_packaging_attr).
                packaging_attr = _find_packaging_attr(attribute_values)
                if packaging_attr is not None:
                    total_cards = item.get("quantity", 1) * (deck_size or 1)
                    _, remainder = divmod(total_cards, 25)
                    boxes: List[str] = []
                    if 1 <= remainder <= 10:
                        boxes.append(_PACKAGING_SMALL)
                    if total_cards >= 11:
                        boxes.append(_PACKAGING_MEDIUM)
                    packaging_attr["value"] = boxes
            # Parallel-card orders carry the generated barcode as the stock
            # number: barcode + zero padding + item index, fixed 15 digits
            if order.type == OrderType.PARALLEL_CARD and order.barcode:
                line_item["supplierStockNo"] = parallel_card_item_barcode(order.barcode, idx)
            line_items.append(line_item)

        # Order totals mirroring the legacy API's orderTotals block:
        # SUBTOTAL sums unitPrice x ordered quantity of the line items
        # above — line items whose qty was folded into a Size_of_deck
        # attribute price at the folded count (the attribute value), not
        # the wire qty of 1. TAX and SHIPPING have no source in the
        # gateway and default to 0, making ORDER_TOTAL equal to SUBTOTAL.
        def _billing_qty(li: Dict[str, Any]) -> int:
            size_attr = _find_size_of_deck_attr(li.get("attributeValues") or [])
            if size_attr is not None:
                try:
                    return int(size_attr.get("value"))
                except (TypeError, ValueError):
                    return 0
            return li["qty"] or 1

        subtotal = round(
            sum(
                (li["unitPrice"] or 0) * _billing_qty(li)
                for li in line_items
            ),
            2,
        )
        payload = {
            "thirdOrderId": order.order_id,
            "thirdOrderNumber": self.qpmn_external_order_number(session, order),
            "items": line_items,
            "currency": self.fetch_currency_from_qpmn(order.store_id),
            "shippingMethod": self.fetch_shipping_method_from_qpmn(order.store_id),
            "paymentMethod": settings.QPMN_PAYMENT_METHOD,
            "deliveryAddress": self._address_to_legacy_payload(delivery_address),
            "billingAddress": self._address_to_legacy_payload(billing_address),
            "orderTotals": [
                {"name": "TAX", "value": 0.0},
                {"name": "SHIPPING", "value": 0.0},
                {"name": "SUBTOTAL", "value": subtotal},
                {"name": "ORDER_TOTAL", "value": subtotal},
            ],
        }

        logger.info("[OrderService] Built legacy payload for order %s", order_id)
        return payload

    def _build_open_api_payload(
        self,
        session: Session,
        order_id: str,
    ) -> Dict[str, Any]:
        """
        Build payload for the Open API create-order endpoint.

        POST {QPMN_OPEN_API_URL}/orders
        Uses: externalId, externalOrderNumber, quantity, productDesignData, etc.
        """
        order, contexts, addresses = self._prepare_order_and_skus(session, order_id)
        delivery_address, billing_address = addresses

        line_items: List[Dict[str, Any]] = []
        for idx, ctx in enumerate(contexts, start=1):
            item = ctx["item"]
            sku = ctx["sku"]
            properties = ctx["properties"]
            customize_project = ctx["customize_project"]

            product_design_data = self._convert_customize_to_product_design_data(
                customize_project, properties,
            )

            line_item = {
                # Echoes the third-party item id from the original order
                # payload (order_data.items[].sourceItemId, falling back to
                # items[].sku) so QPMN webhooks return the same value back;
                # storeProductId below keeps the internal id.
                "externalId": item.get("sourceItemId") or item.get("sku"),
                "unitPrice": sku.unit_price or 0,
                "storeProductId": sku.sku_id,
                "quantity": item.get("quantity", 1),
                # JSON metafield on the line item: sku prefers the item
                # description (order_data.items[].description) and falls back
                # to the item sku; productName comes from the item's
                # extraData (placeholder "Not provided by VFS" when missing).
                "metadata": {
                    "sku": item.get("description") or item.get("sku") or "",
                    "productName": self._extract_product_name(item),
                },
                "productDesignData": product_design_data,
            }
            # Parallel-card orders carry the generated barcode as the stock
            # number: barcode + zero padding + item index, fixed 15 digits
            if order.type == OrderType.PARALLEL_CARD and order.barcode:
                line_item["supplierStockNo"] = parallel_card_item_barcode(order.barcode, idx)
            line_items.append(line_item)

        # Fetched once and shared by the top-level currency field and
        # priceInfo.currency (the fetch is an HTTP call to QPMN).
        payload_currency = self.fetch_currency_from_qpmn(order.store_id)
        payload = {
            "externalId": order.order_id,
            "externalOrderNumber": self.qpmn_external_order_number(session, order),
            "shippingMethod": self.fetch_shipping_method_from_qpmn(order.store_id),
            "paymentMethod": settings.QPMN_PAYMENT_METHOD,
            "currency": payload_currency,
            "deliveryAddress": self._address_to_open_api_payload(session, delivery_address),
            "billingAddress": self._address_to_open_api_payload(session, billing_address),
            # Order price summary: subtotal sums the same unitPrice x quantity
            # the line items above carry; discount/shipping/tax have no source
            # in the gateway and default to 0.
            "priceInfo": {
                "currency": payload_currency,
                "subtotal": round(
                    sum(
                        (li["unitPrice"] or 0) * (li["quantity"] or 1)
                        for li in line_items
                    ),
                    2,
                ),
                "discount": 0.0,
                "shipping": 0.0,
                "tax": 0.0,
            },
            "items": line_items,
        }
        logger.info("[OrderService] Built Open API payload for order %s", order_id)
        return payload

    @staticmethod
    def _extract_product_name(item: Dict[str, Any]) -> str:
        """
        Extract ``productName`` from an order item's ``extraData``.

        ``extraData`` arrives in either shape (VFS sends both): a list of
        arbitrary entries, or a single object (treated as a one-entry
        list). The first dict entry carrying a ``productName`` key wins;
        returns the placeholder ``"Not provided by VFS"`` when the key is
        missing from every entry (kept non-empty so QPMN-side consumers
        and printed labels always show a traceable value).
        """
        extra = item.get("extraData")
        entries = [extra] if isinstance(extra, dict) else (extra or [])
        for entry in entries:
            if isinstance(entry, dict) and entry.get("productName") is not None:
                return str(entry["productName"])
        return "Not provided by VFS"

    def _convert_customize_to_product_design_data(
        self,
        customize_project: Dict[str, Any],
        properties: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Convert legacy ``customizeProject`` to Open API ``productDesignData``.

        The path is picked by the INPUT structure, not the SKU's api_version
        (a store can mix both SKU shapes): a dict that already carries the
        Open API ``designData`` key passes it through unchanged; a legacy
        ``designs`` dict converts to ``designData`` + ``designAttributeValues``
        (from ``properties``).
        """
        if "designData" in customize_project:
            # Already the Open API structure — pass through
            return {"designData": customize_project.get("designData", [])}

        design_attribute_values: List[Dict[str, Any]] = []
        designs = customize_project.get("designs", [])

        # Group designs by materialPath — each unique material becomes one
        # designData entry with multiple views.
        material_groups: Dict[str, List[Dict[str, Any]]] = {}
        material_order: List[str] = []
        for design in designs:
            material_path = design.get("materialPath", "")
            if material_path not in material_groups:
                material_groups[material_path] = []
                material_order.append(material_path)
            material_groups[material_path].append(design)

        design_data: List[Dict[str, Any]] = []
        for material_path in material_order:
            group_designs = material_groups[material_path]
            code = base64.b64encode(material_path.encode()).decode() if material_path else ""

            views: List[Dict[str, Any]] = []
            for gdesign in group_designs:
                side = gdesign.get("side", "")
                page_content_designs = gdesign.get("pageContentDesigns", [])

                view_designs: List[Dict[str, Any]] = []
                for pcd in page_content_designs:
                    effect_images: List[Dict[str, Any]] = []
                    effect = pcd.get("effect")
                    image = pcd.get("image")
                    if effect and image:
                        effect_images.append({"effect": effect, "imageUrl": image})

                    view_designs.append({
                        "index": pcd.get("pageContentIndex", 0),
                        "effectImages": effect_images,
                    })

                views.append({"code": side, "designs": view_designs})

            design_data.append({"code": code, "views": views})

        # Convert properties dict to designAttributeValues list
        for key, value in properties.items():
            design_attribute_values.append({"code": key, "value": value})

        return {
            "designData": design_data,
            "designAttributeValues": design_attribute_values,
        }

    def _address_to_legacy_payload(self, address: Address) -> Dict[str, Any]:
        """Convert Address model to legacy API payload format."""
        return {
            "country": to_iso_country_code(address.country),
            "state": address.state,
            "city": address.city,
            "address_1": address.address1,
            "address_2": address.address2,
            "postcode": address.postcode,
            "first_name": address.first_name,
            "last_name": address.last_name,
            "phone": address.phone,
            "mobile": address.mobile,
            "email": address.email,
            "company": address.company,
        }

    def _address_to_open_api_payload(self, session: Session, address: Address) -> Dict[str, Any]:
        """Convert Address model to Open API payload format."""
        state_code = get_state_code(session, address.state)
        payload: Dict[str, Any] = {
            "countryCode": to_iso_country_code(address.country),
            "country": address.country,
            "state": address.state,
            "city": address.city,
            "address_1": address.address1,
            "address_2": address.address2,
            "postCode": address.postcode,
            "firstName": address.first_name,
            "lastName": address.last_name,
            "phone": address.phone,
            "mobile": address.mobile,
            "email": address.email,
            "company": address.company,
        }
        if state_code:
            payload["stateCode"] = state_code
        return payload

    def _get_order_thumbnail(self, file_url: str) -> Optional[str]:
        """
        Use QPMN existing preview thumbnail URL

        Args:
            file_url: URL of the desing file

        Returns:
            URL of the uploaded thumbnail image, or None if failed
        """
        dimension = 320
        extension = 'png'
        return f"{file_url}/{dimension}/{dimension}/{extension}"

    def fetch_shipping_method_from_qpmn(self, store_id: str) -> str:
        """
        Fetch the default shipping method code from QPMN CGP API.

        Args:
            store_id: Store identifier

        Returns:
            The first shipping method code found, or "Standard" as fallback.
        """
        try:
            store_key = client_service.get_store_key_by_id(store_id)
            if not store_key:
                logger.warning("[OrderService] No store_key found for store_id=%s, falling back to 'Standard'", store_id)
                _capture_shipping_alert("NO_STORE_KEY", store_id=store_id)
                return "Standard"

            api_base, _ = client_service.get_qpmn_urls(store_id)
            api_url = f"{api_base}/store/{store_id}/default/shippingMethod"
            headers = {
                "Authorization": f"Basic {store_key}",
                "Content-Type": _JSON_CONTENT_TYPE,
            }

            with httpx.Client(timeout=15.0) as client:
                response = client.get(api_url, headers=headers)
                response.raise_for_status()
                data = response.json()

            shippings = (
                data.get("data", {})
                .get("storeDefaultShippings", [])
            )
            if shippings:
                code = shippings[0].get("code", "Standard")
                logger.info("[OrderService] Fetched shipping method '%s' for store_id=%s", code, store_id)
                return code

            logger.warning("[OrderService] No storeDefaultShippings in response for store_id=%s, falling back to 'Standard'", store_id)
            _capture_shipping_alert("EMPTY_RESPONSE", store_id=store_id)
            return "Standard"

        except Exception as e:
            logger.warning("[OrderService] Failed to fetch shipping method for store_id=%s: %s, falling back to 'Standard'", store_id, e)
            _capture_shipping_alert("FETCH_FAILED", store_id=store_id, exc=e)
            return "Standard"

    def verify_store_credentials(self, store_id: str, store_key: str) -> Tuple[bool, str]:
        """
        Verify a store_id + store_key pair against the QPMN CGP API.

        Issues the same request fetch_currency_from_qpmn makes
        (GET /partner/stores/{store_id} with Basic store_key auth) but takes
        the key from the caller — during client creation the pair is not in
        the DB yet. Unlike the currency fetch, a failure here is an expected
        user error (unknown store or bad authorization), so NO Sentry alert
        is captured (_capture_currency_alert stays untouched); the outcome
        is simply reported back to the caller.

        Returns:
            (True, "") when the store exists and the key authorizes,
            otherwise (False, human-readable reason).
        """
        api_base, _ = client_service.get_qpmn_urls(store_id)
        api_url = f"{api_base}/partner/stores/{store_id}"
        headers = {
            "Authorization": f"Basic {store_key}",
            "Content-Type": _JSON_CONTENT_TYPE,
        }
        try:
            with httpx.Client(timeout=15.0) as client:
                response = client.get(api_url, headers=headers)
        except Exception as e:
            logger.warning(
                "[OrderService] Store verification request failed for store_id=%s: %s",
                store_id, e,
            )
            return False, f"QPMN request failed: {e}"

        if response.status_code in (401, 403):
            return False, f"authorization rejected (HTTP {response.status_code})"
        if response.status_code == 404:
            return False, "store not found (HTTP 404)"
        if response.status_code >= 400:
            return False, f"unexpected HTTP {response.status_code}"

        body = response.json() if response.content else {}
        if not isinstance(body, dict):
            body = {}
        # QPMN can reject a request with HTTP 200 + success=false (error
        # details in data.message — same convention as qpmn_webhook.py), so an
        # invalid store_key must not pass verification in that case either.
        if not body.get("success", True):
            error = body.get("data") if isinstance(body.get("data"), dict) else {}
            reason = error.get("message") or "request rejected by QPMN"
            return False, f"QPMN rejected the request: {reason}"

        data = body.get("data")
        if not isinstance(data, dict) or not data:
            return False, "store details missing in QPMN response"
        return True, ""

    def fetch_currency_from_qpmn(self, store_id: str) -> str:
        """
        Fetch the store currency code from QPMN CGP API.

        GET {QPMN_API_URL}/partner/stores/{store_id}
        Returns data.currencyCode, or "CNY" as fallback.

        Args:
            store_id: Store identifier

        Returns:
            ISO currency code (e.g. "HKD", "USD"), or "CNY" if unavailable.
        """
        try:
            store_key = client_service.get_store_key_by_id(store_id)
            if not store_key:
                logger.warning("[OrderService] No store_key found for store_id=%s, falling back to 'CNY'", store_id)
                _capture_currency_alert("NO_STORE_KEY", store_id=store_id)
                return "CNY"

            api_base, _ = client_service.get_qpmn_urls(store_id)
            api_url = f"{api_base}/partner/stores/{store_id}"
            headers = {
                "Authorization": f"Basic {store_key}",
                "Content-Type": _JSON_CONTENT_TYPE,
            }

            with httpx.Client(timeout=15.0) as client:
                response = client.get(api_url, headers=headers)
                response.raise_for_status()
                data = response.json()

            currency_code = data.get("data", {}).get("currencyCode")
            if currency_code:
                logger.info("[OrderService] Fetched currency '%s' for store_id=%s", currency_code, store_id)
                return currency_code

            logger.warning("[OrderService] No currencyCode in response for store_id=%s, falling back to 'CNY'", store_id)
            _capture_currency_alert("EMPTY_RESPONSE", store_id=store_id)
            return "CNY"

        except Exception as e:
            logger.warning("[OrderService] Failed to fetch currency for store_id=%s: %s, falling back to 'CNY'", store_id, e)
            _capture_currency_alert("FETCH_FAILED", store_id=store_id, exc=e)
            return "CNY"
        
# Singleton instance
order_service = OrderService()
