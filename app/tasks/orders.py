"""Order processing Celery tasks."""
import json
import logging
import os
import tempfile
import httpx
import sentry_sdk
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone
from sqlmodel import Session, select
from app.core.celery import celery_app
from app.core.database import engine
from app.core.config import settings
from app.core.rabbitmq import QUEUE_ORDER_PUBLISHING, QUEUE_ORDER_VALIDATING, QUEUE_ORDER_PUSHING
from app.models.order import Order, OrderStatus, OrderType, can_transition, OMS_STATUS_MAP
from app.models.order_cancel_record import OrderCancelRecord, OrderCancelRecordStatus
from app.models.address import Address, AddressType
from app.models.webhook_log import WebhookLog, WebhookDirection, WebhookProcessStatus
from app.core.sentry_alerts import ALERTS, capture_integration_alert
from app.services.file import file_service
from app.services.sku_matching import find_sku_by_ref, design_file_key, find_parallel_card_sku
from app.services.watermark import watermark_to_png, WATERMARK_TEXT
from app.services.client import client_service
from app.services.oms import oms_service, OMSRetryableError
from app.services.packing import (
    build_label_pdf,
    build_packing_slip_pdf,
    label_filename,
    label_file_key,
    packing_slip_filename,
    safe_source_ref,
    PACKING_SLIP_FILE_KEY,
)
from app.models.notification import NotificationLevel
from app.services.order_notifications import enqueue_status_change_email, record_status_change

logger = logging.getLogger(__name__)

# When DEBUG is enabled, emit this module's debug logs (e.g. QPMN push
# payload/response dumps) even under the worker's default INFO level.
if settings.DEBUG:
    logger.setLevel(logging.DEBUG)

_PUSH_ALERTS = ALERTS["push"]

# ---------------------------------------------------------------------------
# Packing document generation feature flags (code-level, no DB/table fields).
# Set to True to enable the corresponding document in
# _generate_packing_documents; both default to False so nothing runs until
# explicitly opted in.
# ---------------------------------------------------------------------------
PACKING_SLIP_ENABLED = False


def _capture_push_alert(alert_key: str, order_id: str, **format_args) -> None:
    """Capture a push_order failure to Sentry, tagged for alert-rule filtering.

    ``order_queue=order_pushing`` matches QUEUE_ORDER_PUSHING, letting Sentry
    alert rules target this queue specifically.
    """
    capture_integration_alert(
        _PUSH_ALERTS[alert_key],
        order_id=order_id,
        format_args={"order_id": order_id, **format_args},
        order_queue=QUEUE_ORDER_PUSHING,
    )


def _exponential_backoff(base: int, retry_count: int, cap: int) -> int:
    """Calculate exponential backoff delay: min(base * 2^retry_count, cap)."""
    return min(base * (2 ** retry_count), cap)


def _extract_store_order_item_ids(data: Any) -> List[str]:
    """Pull the QPMN-assigned id of every pushed order item out of the
    create-order response's ``data``, so later ``order_item_produced``
    webhooks (keyed by these same ids) can be matched against the full set
    to detect "all items produced" (TI-65).

    Legacy API: ``data.orderItems[].orderItemId``.
    Open API: ``data.items[].id``.
    """
    if not isinstance(data, dict):
        return []
    item_ids: List[str] = []
    for item in data.get("orderItems") or data.get("items") or []:
        if not isinstance(item, dict):
            continue
        item_id = item.get("orderItemId") or item.get("id")
        if item_id is not None:
            item_ids.append(str(item_id))
    return item_ids


_ADDRESS_FIELDS = (
    "country", "state", "city", "address1", "address2", "postcode",
    "first_name", "last_name", "phone", "mobile", "email", "company",
)


def _attach_addresses_to_order(
    session: Session, order: Order, fetched: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Copy freshly fetched/base addresses onto *order*, keyed by its internal
    order_id — the push payload lookup (``Address.order_id == order.order_id``)
    only finds rows keyed that way, while OMS rows are keyed by the orderNo
    used for the fetch. Replaces any rows previously attached to this order.
    """
    for existing in session.exec(
        select(Address).where(Address.order_id == order.order_id)
    ).all():
        session.delete(existing)

    attached: Dict[str, Any] = {}
    for key in ("delivery", "billing"):
        src = fetched.get(key)
        if src is None:
            continue
        attached[key] = Address(
            **{field: getattr(src, field) for field in _ADDRESS_FIELDS},
            order_id=order.order_id,
            type=src.type,
        )
        session.add(attached[key])
    session.commit()
    return attached


def _resolve_parallel_card_addresses(session: Session, order: Order) -> Dict[str, Any]:
    """
    Resolve addresses for a parallel-card order.

    Parallel cards ship to the base card's address:
    1. reuse the base order's stored addresses when present (copied onto
       this order);
    2. otherwise fetch from OMS with the base card's bare OMS order number
       (VFS prefix and parallel suffix stripped — see oms_order_no).
    """
    from app.services.order import order_service, oms_order_no

    parent = order_service.find_parallel_card_parent(
        session, order.source_order_id, store_id=order.store_id
    )
    if parent:
        # Base-card rows are keyed by the parent's source_order_id (the
        # current fetch key); older rows may still be keyed by the parent UUID.
        rows = session.exec(
            select(Address).where(
                Address.order_id.in_([parent.order_id, parent.source_order_id])
            )
        ).all()
        fetched = {
            "delivery": next((a for a in rows if a.type == AddressType.DELIVERY), None),
            "billing": next((a for a in rows if a.type == AddressType.BILLING), None),
        }
        if fetched["delivery"]:
            if not fetched["billing"]:
                # Base stored delivery only — ask OMS for the missing billing
                # with the bare OMS order number, otherwise the push payload
                # falls back to billing == delivery.
                oms_no = oms_order_no(order.source_order_id)
                logger.info(
                    f"[Celery] Base-card {parent.source_order_id} has no billing "
                    f"address for parallel card {order.order_id}, fetching from "
                    f"OMS with orderNo {oms_no}"
                )
                oms_fetched = oms_service.fetch_order_addresses(oms_no, session, store_id=order.store_id)
                fetched["billing"] = oms_fetched.get("billing")
            logger.info(
                f"[Celery] Reusing base-card {parent.source_order_id} addresses "
                f"for parallel card {order.order_id}"
            )
            return _attach_addresses_to_order(session, order, fetched)

    oms_no = oms_order_no(order.source_order_id)
    logger.info(
        f"[Celery] No base-card addresses for parallel card {order.order_id}, "
        f"fetching from OMS with orderNo {oms_no}"
    )
    fetched = oms_service.fetch_order_addresses(oms_no, session, store_id=order.store_id)
    return _attach_addresses_to_order(session, order, fetched)


@celery_app.task(bind=True, name="tasks.orders.publish_order", queue=QUEUE_ORDER_PUBLISHING)
def publish_order(self, order_data: Dict[str, Any]) -> bool:
    """
    Publish (process) an order: download files, upload to QPMN,
    then chain to validate_order.

    Args:
        order_data: Order data dictionary.

    Returns:
        True if successful, False otherwise.
    """
    order_id = order_data.get("order_id")
    logger.info(f"[Celery] Publishing order task: order_id={order_id}")

    try:
        with Session(engine) as session:
            order = session.exec(
                select(Order).where(Order.order_id == order_id)
            ).first()

            if not order:
                logger.error(f"[Celery] Order not found: {order_id}")
                return False

            if not can_transition(order.status, OrderStatus.PENDING):
                logger.error(
                    f"[Celery] Invalid state transition for order {order_id}: "
                    f"{order.status.value} -> {OrderStatus.PENDING.value}"
                )
                return False

            # An OMS cancel request arrived before this order did (404 at the
            # time) — cancel it locally right away instead of publishing: the
            # order has not been pushed to QPMN yet, so no QPMN cancel API
            # call is needed. OMS submits its own bare order number, while
            # the arriving order stores the VFS-prefixed id — match either.
            from app.services.order import oms_order_no
            pending_cancel = session.exec(
                select(OrderCancelRecord).where(
                    OrderCancelRecord.source_order_id.in_([
                        order.source_order_id,
                        oms_order_no(order.source_order_id),
                    ]),
                    OrderCancelRecord.status == OrderCancelRecordStatus.PENDING,
                )
            ).first()
            if pending_cancel:
                cancel_reason = pending_cancel.reason or "no reason given"
                cancel_msg = (
                    "Order cancelled on arrival by pending OMS cancel "
                    f"request ({cancel_reason})"
                )
                from_status, level = record_status_change(
                    order, OrderStatus.CANCELLED, "order_cancelled", cancel_msg,
                    worker="order_publishing",
                    extra={"source": "pending_oms_cancel"},
                )
                pending_cancel.status = OrderCancelRecordStatus.PROCESSED
                pending_cancel.order_id = order.order_id
                pending_cancel.processed_message = cancel_msg
                session.add(order)
                session.add(pending_cancel)
                session.commit()
                enqueue_status_change_email(
                    session, order, from_status, OrderStatus.CANCELLED, level, cancel_msg
                )
                logger.info(
                    "[Celery] Order %s (source_order_id=%s) cancelled by pending "
                    "OMS cancel record instead of publishing",
                    order_id, order.source_order_id,
                )
                return True

            publish_msg = "Order publishing started by celery worker"
            from_status, level = record_status_change(
                order, OrderStatus.PENDING, "order_publishing_started", publish_msg,
            )
            session.add(order)
            session.commit()
            enqueue_status_change_email(session, order, from_status, OrderStatus.PENDING, level, publish_msg)
            logger.info(f"[Celery] Order {order_id} status updated to PENDING")

            # Rework orders ship with their design files pre-populated from
            # the parent order's QPMN file-library entries (see
            # order_service.create_reorder_order): the parent's
            # items[].components[].path URLs are 24h-expiring OSS pre-signed
            # links, long dead by rework time, so there is nothing to
            # download or upload here — skip straight to validation.
            if order.type == OrderType.REWORK:
                if not order.files:
                    _mark_order_failed(
                        order_id, "Rework order has no reusable design files"
                    )
                    return False
                _append_order_log(
                    order,
                    "rework_files_reused",
                    "Rework order: reusing design files uploaded by the parent order",
                )
                session.add(order)
                session.commit()
                logger.info(
                    "[Celery] Rework order %s: reusing %d parent design file entry(ies)",
                    order_id,
                    len(order.files),
                )
                # Chain to validate_order (same payload shape as the
                # publish chain below).
                task_payload = {
                    "order_id": order.order_id,
                    "source_order_id": order.source_order_id,
                    "status": order.status.value,
                    "created_at": order.created_at.isoformat() if order.created_at else None,
                }
                validate_order.apply_async(args=[task_payload])
                return True

            uploaded_files: Dict = {}
            products = order.order_data.get("items", [])
            store_id = order.store_id
            store_key = client_service.get_store_key_by_id(store_id)
            # Parallel-card orders: every design file must reach QPMN as a
            # PNG stamped with the "Topps Now 客供產品" watermark (PDFs are
            # split, then stamped and rasterized; images are stamped directly).
            is_parallel_card = order.type == OrderType.PARALLEL_CARD
            file_quantity = 0
            file_index = 0
            # PDF->PNG converted page count (CONVERT_TO_PNG), logged once
            # alongside the upload summary below
            png_file_count = 0
            with tempfile.TemporaryDirectory(prefix=f"order_{order_id}_") as tmp_dir:
                for product in products:
                    components = product.get("components", [])
                    sku = product.get("sku", None)
                    # Resolve items[].sku (internal id, literal source_sku,
                    # or source_sku regex pattern) to the internal sku_id so
                    # order.files keys always use the original QPMN id.
                    # Scoped to the order's store so a catch-all pattern on
                    # another store's SKU can never capture this order.
                    # Parallel cards try the "-PARALLEL"-suffixed ref first
                    # (dedicated product) with plain-ref fallback.
                    if sku:
                        sku_row = (
                            find_parallel_card_sku(session, sku, store_id=store_id)
                            if is_parallel_card
                            else find_sku_by_ref(
                                session, sku, active_only=False,
                                match_internal_id=True, store_id=store_id,
                            )
                        )
                        if sku_row:
                            sku = sku_row.sku_id
                    for component in components:
                        file_url = component.get("path", None)
                        if not file_url:
                            file_index +=1
                            continue

                        logger.info(f"[Celery] Processing SKU [{sku}] file: {file_url}")
                        item_files = []
                        try:
                            success, result = file_service.download_file(file_url, tmp_dir)
                            if not success:
                                _mark_order_failed(order_id,"Cannot download design files")
                                logger.error(f"File: [{file_url}] download failed") 
                                return True

                            if result.lower().endswith(".pdf"):
                                page_files = file_service.split_pdf(result, tmp_dir)
                                if not page_files:
                                    _mark_order_failed(order_id,"Cannot split PDF file")
                                    logger.error(f"File: [{file_url}] PDF split failed") 
                                    return True
                            elif result.lower().endswith((".jpg", ".jpeg", ".png")):
                                page_files = [result]
                            else:
                                _mark_order_failed(order_id, f"Unsupported file format: {file_url}")
                                logger.error(f"File: [{file_url}] unsupported format, only pdf/jpg/png are supported")
                                return True
                            # CONVERT_TO_PNG: render the split single-page
                            # PDFs to PNG before upload; image files pass
                            # through unchanged (parallel-card files are
                            # watermarked to PNG below regardless)
                            if settings.CONVERT_TO_PNG:
                                converted_files: List[str] = []
                                for page_file in page_files:
                                    if not page_file.lower().endswith(".pdf"):
                                        converted_files.append(page_file)
                                        continue
                                    png_path = file_service.pdf_to_png(page_file, tmp_dir)
                                    if not png_path:
                                        _mark_order_failed(order_id, "Cannot convert design PDF to PNG")
                                        logger.error(f"File: [{page_file}] PDF to PNG conversion failed")
                                        return True
                                    converted_files.append(png_path)
                                    png_file_count += 1
                                page_files = converted_files

                            for page_file in page_files:
                                if is_parallel_card:
                                    try:
                                        page_file = watermark_to_png(page_file, tmp_dir)
                                    except Exception as wm_err:
                                        _mark_order_failed(order_id, f"Cannot watermark design files: {wm_err}")
                                        logger.error(f"File: [{page_file}] watermark failed: {wm_err}", exc_info=True)
                                        return True
                                upload_result = file_service.upload_to_qpmn(page_file, store_key, store_id=store_id)
                                if not upload_result:
                                    _mark_order_failed(order_id,"Cannot upload design files")
                                    logger.error(f"File: [{page_file}] upload failed")
                                    return True
                                item_files.append(upload_result)
                            # order.files key: items[].sourceItemId when the
                            # source platform provides one, else the
                            # historical {resolved_sku}-{item_index}.
                            uploaded_files.setdefault(
                                design_file_key(product, sku, file_index), []
                            ).extend(item_files)
                            
                        except Exception as file_err:
                            logger.error(
                                f"[Celery] Failed to process file {file_url}: {file_err}",
                                exc_info=True,
                            )
                    file_index+=1
                    file_quantity += len(item_files)
                if uploaded_files:
                    order.files = uploaded_files
                    if is_parallel_card:
                        _append_order_log(
                            order,
                            "parallel_card_watermarked",
                            f"Applied '{WATERMARK_TEXT}' watermark to {file_quantity} file(s) before QPMN upload",
                        )
                    if png_file_count:
                        _append_order_log(
                            order,
                            "design_files_converted_to_png",
                            f"Converted {png_file_count} design PDF page(s) to PNG "
                            f"({settings.PDF_TO_PNG_DPI} dpi) before QPMN upload",
                        )
                    session.add(order)
                    session.commit()
                    logger.info(
                        f"[Celery] Saved {file_quantity} file(s) to order {order_id}"
                    )

            # Chain to validate_order
            task_payload = {
                "order_id": order.order_id,
                "source_order_id": order.source_order_id,
                "status": order.status.value,
                "created_at": order.created_at.isoformat() if order.created_at else None,
            }
            validate_order.apply_async(args=[task_payload])
            return True

    except Exception as e:
        logger.error(f"[Celery] Failed to publish order {order_id}: {e}", exc_info=True)
        _mark_order_failed(order_id, str(e))
        return False


def _ship_to_lines(addr: Optional[Address]) -> List[str]:
    """
    Render the delivery Address as the packing slip ship-to block:
    street lines, "city, state country postcode", Phone, Attn (name) —
    matching the Topps packing list layout. Missing parts are skipped.
    """
    if addr is None:
        return []
    lines: List[str] = []
    if addr.address1:
        lines.append(addr.address1)
    if addr.address2:
        lines.append(addr.address2)
    locality = ", ".join(p for p in (addr.city, addr.state) if p)
    country_post = " ".join(p for p in (addr.country, addr.postcode) if p)
    location = ", ".join(p for p in (locality, country_post) if p)
    if location:
        lines.append(location)
    if addr.phone:
        lines.append(f"Phone: {addr.phone}")
    name = " ".join(p for p in (addr.first_name, addr.last_name) if p)
    if name:
        lines.append(f"Attn: {name}")
    return lines


def _generate_packing_documents(session: Session, order: Order) -> None:
    """
    Generate, upload and record the order's packing documents:

      - one packing label PDF per line item (Topps product label);
      - one A4 packing slip (packing list) per order.

    Field conventions match the QPMN line-item metadata: SKU prefers the
    item description and falls back to the item sku; productName comes from
    the item's extraData (placeholder "Not provided by VFS" when missing).
    Documents are auxiliary: a
    missing store_key, a generation failure or an upload failure is logged
    (order.logs) without failing the validation.
    """
    from app.services.order import order_service  # lazy import, avoids circular dependency

    # Per-client switch (clients.enable_brand_label) — replaces the old
    # global BRAND_LABEL_ENABLED env var.
    if not client_service.get_brand_label_enabled(order.store_id):
        return

    store_key = client_service.get_store_key_by_id(order.store_id) if order.store_id else None
    if not store_key:
        logger.warning(
            "[Celery] No store_key for order %s, skipping packing documents generation",
            order.order_id,
        )
        _append_order_log(order, "packing_label_skipped", "Packing documents generation skipped: no store_key")
        session.add(order)
        session.commit()
        return

    items = (order.order_data or {}).get("items", [])
    doc_files: Dict[str, List[Any]] = {}
    generated = uploaded = 0

    # Per-client label template (clients.brand_label_lines); None/empty
    # means the client has not configured one — label PDF generation will
    # be skipped for that client (no fallback default template exists).
    label_template = client_service.get_brand_label_lines(order.store_id)

    # Staging folder for the generated documents
    # ({BRAND_LABEL_LOCAL_DIR}/packing/<source_order_id>/): each file is
    # removed right after its successful upload — only failed uploads (and
    # their inputs) stay behind for inspection.
    docs_dir = os.path.join(
        settings.BRAND_LABEL_LOCAL_DIR, "packing", safe_source_ref(order.source_order_id),
    )
    os.makedirs(docs_dir, exist_ok=True)

    def _remove_local(path: Optional[str]) -> None:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError as exc:
                logger.warning("[Celery] Could not remove %s: %s", path, exc)

    for item_index, item in enumerate(items):
        dest_path = os.path.join(docs_dir, label_filename(order.source_order_id, item_index))
        if not build_label_pdf(
            dest_path,
            product_name=order_service._extract_product_name(item),
            sku=item.get("description") or item.get("sku") or "",
            template_lines=label_template,
        ):
            continue
        generated += 1
        upload_result = file_service.upload_to_qpmn(dest_path, store_key, store_id=order.store_id)
        if not upload_result:
            logger.error(
                "[Celery] Packing label upload failed for order %s item %s",
                order.order_id, item_index,
            )
            continue
        uploaded += 1
        doc_files[label_file_key(item_index)] = [upload_result]
        _remove_local(dest_path)

    # --- Packing slip (A4) ---
    # Code-level feature flag: flip PACKING_SLIP_ENABLED at module top to
    # opt in. Default False keeps QPMN-generated slips as the source of
    # truth; when True, this function also builds and uploads one.
    thumb_paths: List[str] = []
    if PACKING_SLIP_ENABLED:
        # Packing slip inputs: ship-to from the delivery address just attached
        # by the validation step; per-item thumbnail from the order's uploaded
        # design files (order.files "{sku_id}-{item_index}" first URL).
        delivery_address = session.exec(
            select(Address).where(
                Address.order_id == order.order_id,
                Address.type == AddressType.DELIVERY,
            )
        ).first()
        # Tolerate both real newlines and literal "\n" sequences (dotenv quoting
        # keeps "\n" as two characters unless the value is double-quoted).
        ship_from_lines = [
            ln.strip()
            for ln in settings.BRAND_LABEL_SHIP_FROM.replace("\\n", "\n").split("\n")
            if ln.strip()
        ]
        ship_to_lines = _ship_to_lines(delivery_address)
        slip_rows: List[Dict[str, Any]] = []
        total_qty = 0
        files_dict = order.files or {}
        for item_index, item in enumerate(items):
            qty = item.get("quantity", 1) or 1
            total_qty += qty

            image_path = None
            sku_ref = item.get("sku")
            sku_obj = (
                # Same "-PARALLEL"-first resolution as the payload builder
                # so the slip's design-file key matches the pushed payload's.
                find_parallel_card_sku(session, sku_ref, store_id=order.store_id)
                if order.type == OrderType.PARALLEL_CARD
                else find_sku_by_ref(
                    session, sku_ref, active_only=False, match_internal_id=True,
                    store_id=order.store_id,
                )
            ) if sku_ref else None
            if sku_obj:
                item_files = files_dict.get(design_file_key(item, sku_obj.sku_id, item_index)) or []
                file_url = item_files[0].get("url") if item_files else None
                if file_url:
                    ok, result = file_service.download_file(file_url, docs_dir)
                    if ok:
                        image_path = result
                        thumb_paths.append(result)

            slip_rows.append({
                "line": f"{item_index + 1} of {len(items)}",
                "sku": item.get("description") or item.get("sku") or "",
                "product_name": order_service._extract_product_name(item),
                "qty": qty,
                "image_path": image_path,
            })

        slip_path = os.path.join(docs_dir, packing_slip_filename(order.source_order_id))
        if build_packing_slip_pdf(
            slip_path,
            order_number=order.source_order_id,
            date_str=datetime.now(timezone.utc).strftime("%d/%m/%Y"),
            shipping_method=order_service.fetch_shipping_method_from_qpmn(order.store_id or ""),
            ship_from_lines=ship_from_lines,
            ship_to_lines=ship_to_lines,
            item_rows=slip_rows,
            total_qty=total_qty,
        ):
            slip_upload = file_service.upload_to_qpmn(slip_path, store_key, store_id=order.store_id)
            if slip_upload:
                doc_files[PACKING_SLIP_FILE_KEY] = [slip_upload]
                _append_order_log(
                    order,
                    "packing_slip_generated",
                    f"Packing slip generated and uploaded to QPMN "
                    f"({total_qty} total qty, {len(slip_rows)} item row(s))",
                )
                _remove_local(slip_path)
            else:
                logger.error("[Celery] Packing slip upload failed for order %s", order.order_id)
                _append_order_log(order, "packing_slip_upload_failed", "Packing slip upload to QPMN failed")
        else:
            _append_order_log(order, "packing_slip_failed", "Packing slip generation failed")

        # Downloaded thumbnails are embedded in the slip — remove them either way.
        for thumb in thumb_paths:
            _remove_local(thumb)
        # Drop the staging directory when nothing failed (keep it for the
        # leftover failed uploads).
        try:
            os.rmdir(docs_dir)
        except OSError:
            pass

    if doc_files:
        order.files = {**(order.files or {}), **doc_files}
    summary_msg = (
        f"Generated {generated} packing label(s), uploaded {uploaded} to QPMN "
        f"({len(doc_files)} file(s) recorded in order.files)"
    )
    if os.path.isdir(docs_dir) and os.listdir(docs_dir):
        summary_msg += f"; failed-upload copies left at {docs_dir}"
    _append_order_log(order, "packing_labels_generated", summary_msg)
    session.add(order)
    session.commit()


@celery_app.task(bind=True, name="tasks.orders.validate_order", queue=QUEUE_ORDER_VALIDATING)
def validate_order(self, order_data: Dict[str, Any]) -> bool:
    """
    Validate an order: fetch addresses from OMS, then chain to push_order.

    Args:
        order_data: Order data dictionary.

    Returns:
        True if successful, False otherwise.
    """
    order_id = order_data.get("order_id")
    logger.info(f"[Celery] Validating order task: order_id={order_id}")

    try:
        with Session(engine) as session:
            order = session.exec(
                select(Order).where(Order.order_id == order_id)
            ).first()

            if not order:
                logger.error(f"[Celery] Order not found: {order_id}")
                return False

            # Never validate (and thereby revive) an order that moved on
            # while publish_order's file processing was in flight — the
            # dominant case: CANCELLED in PENDING (VFS/OMS/artwork-update
            # recreate; CANCELLED is terminal). Every legitimate entry into
            # this task (the publish chain, the OMS address-retry re-chain)
            # runs with the order in PENDING, so anything else means the
            # order was cancelled/failed out from under us and the task
            # must not touch it again. Replaces the commented-out
            # can_transition check that used to sit here.
            if order.status != OrderStatus.PENDING:
                logger.warning(
                    "[Celery] Order %s is '%s' (not pending) — skipping validation "
                    "so a cancelled order is never revived",
                    order_id, order.status.value,
                )
                return False

            _append_order_log(order, "order_validating_started", "Order validating started by celery worker")
            session.add(order)
            session.commit()
            logger.info(f"[Celery] Order {order_id} validating started")

            # Fetch addresses from OMS (with retry on 503/timeout).
            # OMS identifies orders by orderNo = the platform source order id;
            # our internal order_id (UUID) is unknown to OMS.
            # Parallel-card orders ship to the base card's address: reuse the
            # base order's stored addresses when present, otherwise ask OMS
            # with the base prefix. Either way the rows are re-keyed onto this
            # order so the push payload lookup finds them.
            # Rework orders ship to a copy of the parent order's address (or
            # the shipTo override) stored at creation — OMS does not know the
            # RE-{n}-{root} orderNo at all, so no fetch happens.
            try:
                if order.type == OrderType.REWORK:
                    rows = session.exec(
                        select(Address).where(Address.order_id == order.order_id)
                    ).all()
                    addresses = {
                        "delivery": next(
                            (a for a in rows if a.type == AddressType.DELIVERY), None
                        ),
                        "billing": next(
                            (a for a in rows if a.type == AddressType.BILLING), None
                        ),
                    }
                    logger.info(
                        f"[Celery] Rework order {order_id}: using pre-stored "
                        f"address rows ({len(rows)} row(s))"
                    )
                elif order.type == OrderType.PARALLEL_CARD:
                    addresses = _resolve_parallel_card_addresses(session, order)
                else:
                    # OMS knows the bare order number, never the VFS-prefixed
                    # source_order_id (see oms_order_no).
                    from app.services.order import oms_order_no
                    fetched = oms_service.fetch_order_addresses(
                        oms_order_no(order.source_order_id), session, store_id=order.store_id
                    )
                    addresses = _attach_addresses_to_order(session, order, fetched)
            except OMSRetryableError as oms_exc:
                retry_count = order_data.get("_oms_retry_count", 0)
                max_retries = settings.OMS_VALIDATE_RETRY_COUNT
                base_delay = settings.OMS_VALIDATE_RETRY_COUNTDOWN
                max_delay = settings.OMS_VALIDATE_RETRY_MAX_COUNTDOWN
                if retry_count < max_retries:
                    countdown = _exponential_backoff(base_delay, retry_count, max_delay)
                    order_data["_oms_retry_count"] = retry_count + 1
                    logger.warning(
                        f"[Celery] OMS retryable error for order {order_id} "
                        f"(attempt {retry_count + 1}/{max_retries}), retrying in {countdown}s: {oms_exc}"
                    )
                    _append_order_log(
                        order,
                        "order_oms_retry",
                        f"OMS retryable error (attempt {retry_count + 1}/{max_retries}), retrying in {countdown}s: {oms_exc}",
                    )
                    session.add(order)
                    session.commit()
                    validate_order.apply_async(args=[order_data], countdown=countdown)
                    return True
                else:
                    logger.error(
                        f"[Celery] OMS retryable error for order {order_id} "
                        f"after {max_retries} attempts, marking as FAILED: {oms_exc}"
                    )
                    _mark_order_failed(order_id, f"OMS API failed after {max_retries} retries: {oms_exc}")
                    return False

            logger.info(f"[Celery] OMS addresses for order {order_id}: {addresses}")

            if not addresses.get("delivery"):
                _mark_order_failed(order_id,  "No delivery address returned by OMS")
                return False

            # Re-check right before the write: the order may have been
            # cancelled (VFS/OMS/artwork-update recreate) while the OMS
            # address fetch above was running.
            if _cancelled_while_task_running(session, order, "order validation"):
                return False

            validated_msg = "Order data validated"
            from_status, level = record_status_change(
                order, OrderStatus.VALIDATED, "order_validated", validated_msg,
            )
            session.add(order)
            session.commit()
            enqueue_status_change_email(session, order, from_status, OrderStatus.VALIDATED, level, validated_msg)

            # Packing documents (per-client via clients.enable_brand_label):
            # PDF label per line item plus one A4 packing slip per order,
            # uploaded to the QPMN file library and recorded under
            # order.files "label-{item_index}" / "packing-slip" keys.
            # Failures never block validation — documents are auxiliary.
            _generate_packing_documents(session, order)

            # Packing documents can take a while — re-check before sending
            # the dataready notifications to OMS/VFS and entering COOLING_OFF.
            if _cancelled_while_task_running(session, order, "packing document generation"):
                return False

            # Notify OMS/VFS of the dataready status ourselves — QPMN never
            # sends an order_item_* event for VALIDATED (confirmed with QPMN),
            # so receive_order_status() never gets a chance to raise this one.
            from app.tasks.notifications import notify_oms, notify_vfs  # lazy import, avoids circular dependency

            dataready_status = OMS_STATUS_MAP[OrderStatus.VALIDATED]

            oms_outbound_log = WebhookLog(
                direction=WebhookDirection.OUTBOUND,
                source="OMS",
                order_id=order.order_id,
                source_order_id=order.source_order_id,
                store_order_id=order.store_order_id,
                event_status=OrderStatus.VALIDATED.value,
                payload={
                    "orderNo": order.order_id,
                    "status": dataready_status,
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
                event_status=dataready_status,
                shipments=None,
            )

            vfs_outbound_log = WebhookLog(
                direction=WebhookDirection.OUTBOUND,
                source="VFS",
                order_id=order.order_id,
                source_order_id=order.source_order_id,
                store_order_id=order.store_order_id,
                event_status=OrderStatus.VALIDATED.value,
                payload={
                    "sourceOrderId": order.source_order_id,
                    "status": dataready_status,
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
                event_status=dataready_status,
                shipments=None,
            )

            # Chain to push_order — honoring the client's cooling-off period
            # when configured: the order waits in COOLING_OFF for that many
            # seconds before the push. COOLING_OFF is internal-only (like
            # PENDING/PROCESSING it is never reported to OMS/VFS — the
            # dataready notification above already covers this stage).
            # Parallel-card orders never enter cooling-off: they piggyback on
            # the base card's shipment, so holding them back only delays a
            # shipment the base card may already be part of. Rework orders
            # skip it too: they are created by internal operators, so there
            # is no external party to hold the push for.
            if order.type in (OrderType.PARALLEL_CARD, OrderType.REWORK):
                cooling_off_seconds = 0
            else:
                cooling_off_seconds = client_service.get_cooling_off_seconds(order.store_id)
            if cooling_off_seconds > 0:
                # Re-check before the write — the cancel may have landed
                # while the dataready dispatches above were running.
                if _cancelled_while_task_running(session, order, "cooling-off entry"):
                    return False
                # Snapshot the applied period on the order — the platform
                # frontend reads it (plus the order_cooling_off log timestamp
                # below) to render the countdown; kept after the period ends
                # as a record of what was actually applied.
                order.cooling_off_seconds = cooling_off_seconds
                cooling_msg = f"Order holding in cooling-off for {cooling_off_seconds}s before QPMN push"
                from_status, level = record_status_change(
                    order, OrderStatus.COOLING_OFF, "order_cooling_off", cooling_msg,
                )
                session.add(order)
                session.commit()
                enqueue_status_change_email(session, order, from_status, OrderStatus.COOLING_OFF, level, cooling_msg)
                logger.info(
                    f"[Celery] Order {order_id} status updated to COOLING_OFF "
                    f"(client cooling-off: {cooling_off_seconds}s)"
                )

            task_payload = {
                "order_id": order.order_id,
                "source_order_id": order.source_order_id,
                "status": order.status.value,
                "created_at": order.created_at.isoformat() if order.created_at else None,
            }
            push_order.apply_async(
                args=[task_payload],
                countdown=cooling_off_seconds if cooling_off_seconds > 0 else None,
            )
            return True

    except Exception as e:
        logger.error(f"[Celery] Failed to validate order {order_id}: {e}", exc_info=True)
        _mark_order_failed(order_id, str(e))
        return False


@celery_app.task(bind=True, name="tasks.orders.push_order", queue=QUEUE_ORDER_PUSHING)
def push_order(self, order_data: Dict[str, Any]) -> bool:
    """
    Push a processing order to the QPMN platform.

    Args:
        order_data: Order data dictionary.

    Returns:
        True if successful, False otherwise.
    """
    order_id = order_data.get("order_id")
    logger.info(f"[Celery] Pushing order task: order_id={order_id}")
    try:
        with Session(engine) as session:
            order = session.exec(
                select(Order).where(Order.order_id == order_id)
            ).first()

            if not order:
                logger.error(f"[Celery] Order not found: {order_id}")
                return False

            if not can_transition(order.status, OrderStatus.PROCESSING):
                logger.error(
                    f"[Celery] Invalid state transition for order {order_id}: "
                    f"{order.status.value} -> {OrderStatus.PROCESSING.value}"
                )
                return False

            _append_order_log(order, "order_pushing_started", "Order pushing started by celery worker")

            logger.info(f"[Celery] Order {order_id} pushing to QPMN (current status: {order.status.value})")

            # Build payload via order_service (lazy import to avoid circular dependency)
            from app.services.order import order_service

            # Parallel-card orders: use the parent (base card) order's QPMN
            # store_order_id as the barcode, persisted once before building
            # the payload — retries (503 backoff) reuse the same value, and
            # the payload builders echo it into each item's supplierStockNo
            # zero-padded with the item's 1-based index to a fixed 15 digits
            # (e.g. 4935768626 -> 493576862600001). Without a parent
            # store_order_id (base not pushed yet) barcode stays empty and
            # supplierStockNo is omitted.
            if order.type == OrderType.PARALLEL_CARD and not order.barcode:
                parent = order_service.find_parallel_card_parent(
                    session, order.source_order_id, store_id=order.store_id
                )
                if parent and parent.store_order_id:
                    order.barcode = str(parent.store_order_id)
                    _append_order_log(
                        order, "barcode_generated",
                        f"Barcode {order.barcode} taken from parent order "
                        f"{parent.source_order_id} store_order_id",
                    )
                    session.add(order)
                    session.commit()
                else:
                    logger.warning(
                        f"[Celery] Order {order_id}: parallel card has no parent "
                        f"store_order_id, skipping barcode (supplierStockNo omitted)"
                    )

            payload, order_api_version = order_service.build_push_payload(session, order_id)

            # Persist the payload actually submitted to QPMN (overwritten on
            # each retry) for auditing and replay of the last push attempt.
            order.creation_payload = payload
            session.add(order)
            session.commit()

            # Select API URL based on the order's SKUs' api_version (per-SKU
            # configuration in the skus table). The base URLs follow the
            # order's store — simulated-production stores push to the QPMN
            # release platform (see client_service.get_qpmn_urls).
            use_open_api = order_api_version == "open"
            api_base, open_api_base = client_service.get_qpmn_urls(order.store_id)
            if use_open_api:
                api_url = f"{open_api_base.rstrip('/')}/orders"
            else:
                api_url = f"{api_base}/store/orders"

            store_key = client_service.get_store_key_by_id(order.store_id)
            headers = {"Authorization": f"Basic {store_key}"}
            max_retries = settings.QPMN_PUSH_RETRY_COUNT
            base_delay = settings.QPMN_PUSH_RETRY_COUNTDOWN
            max_delay = settings.QPMN_PUSH_RETRY_MAX_COUNTDOWN
            retry_count = order_data.get("_qpmn_retry_count", 0)
            try:
                with httpx.Client(timeout=30) as client:
                    response = client.post(api_url, json=payload, headers=headers)
                # Handle 503/504 (service unavailable / gateway timeout) -
                # both are transient server-side failures, retry with backoff
                if response.status_code in (503, 504):
                    retry_alert = "RETRY_503" if response.status_code == 503 else "RETRY_504"
                    exhausted_alert = "RETRY_EXHAUSTED_503" if response.status_code == 503 else "RETRY_EXHAUSTED_504"
                    if retry_count < max_retries :
                        countdown = _exponential_backoff(base_delay, retry_count, max_delay)
                        order_data["_qpmn_retry_count"] = retry_count + 1
                        logger.warning(
                            f"[Celery] QPMN returned {response.status_code} for order {order_id} "
                            f"(attempt {retry_count + 1}/{max_retries}), retrying in {countdown}s"
                        )
                        if retry_count == 0:
                            _capture_push_alert(retry_alert, order_id)
                        _append_order_log(
                            order, "order_push_retry",
                            f"QPMN returned {response.status_code} (attempt {retry_count + 1}/{max_retries}), retrying in {countdown}s",
                        )
                        session.add(order)
                        session.commit()
                        push_order.apply_async(args=[order_data], countdown=countdown)
                        return True
                    else:
                        logger.error(
                            f"[Celery] QPMN returned {response.status_code} for order {order_id} "
                            f"after {max_retries} attempts, marking as FAILED"
                        )
                        _capture_push_alert(exhausted_alert, order_id, max_retries=max_retries)
                        _mark_order_failed(order_id, f"QPMN returned {response.status_code} after {max_retries} retries")
                        return False

                result = response.json()
                success = result.get("success", False)

                # Debug: dump the full request payload and response to the log
                # (visible when DEBUG=true — the module logger is raised to
                # DEBUG in that case, overriding the worker's INFO default)
                logger.debug(
                    f"[Celery] Order {order_id} QPMN push debug\n"
                    f"URL: {api_url}\n"
                    f"payload: {json.dumps(payload, ensure_ascii=False, default=str)}\n"
                    f"response: {json.dumps(result, ensure_ascii=False, default=str)}"
                )

                # The QPMN create call can take a while (plus 503 retries) —
                # re-check before writing PROCESSING: a cancel that landed
                # mid-call skipped the QPMN cancel (the order had no
                # store_order_id yet), so QPMN may now hold an order this
                # side considers cancelled.
                if _cancelled_while_task_running(session, order, "QPMN order push"):
                    # Persist the ids QPMN assigned so the created order
                    # stays traceable/cancellable on the QPMN side, but leave
                    # the status CANCELLED — it must not be revived.
                    data = result.get("data", {})
                    store_order_id = data.get("id") or data.get("externalId") or data.get("orderId")
                    if not store_order_id and not isinstance(data, dict):
                        store_order_id = result.get("orderId")
                    if store_order_id:
                        order.store_order_id = store_order_id
                        order.store_order_item_ids = _extract_store_order_item_ids(data) or None
                        _append_order_log(
                            order, "qpmn_push_completed_after_cancel",
                            "QPMN create succeeded after the order was cancelled; "
                            f"store_order_id {store_order_id} recorded — the QPMN-side "
                            "order needs cancellation/reconciliation",
                            level=NotificationLevel.WARNING.value,
                        )
                        session.add(order)
                        session.commit()
                    return False

                if success:
                    # Order pushed successfully - mark as processing
                    push_msg = "Order pushed to QPMN successfully"
                    from_status, level = record_status_change(
                        order, OrderStatus.PROCESSING, "order_push_success", push_msg,
                    )
                    # Legacy API returns orderId in data; Open API returns id in data
                    data = result.get("data", {})
                    store_order_id = data.get("id") or data.get("externalId") or data.get("orderId")
                    if not store_order_id and not isinstance(data, dict):
                        store_order_id = result.get("orderId")
                    order.store_order_id = store_order_id if store_order_id else None
                    # TI-65: record the expected set of QPMN item ids so we
                    # can later tell when every one of them has been produced.
                    item_ids = _extract_store_order_item_ids(data)
                    order.store_order_item_ids = item_ids or None
                    session.add(order)
                    session.commit()
                    enqueue_status_change_email(session, order, from_status, OrderStatus.PROCESSING, level, push_msg)
                    logger.info(f"[Celery] Order {order_id} pushed to QPMN successfully, status -> PROCESSING")
                else:
                    # Order push failed - mark as FAILED and log message (no retry, so this is final)
                    error_message = result.get("data", {}).get("message", "Unknown error")
                    if not error_message and isinstance(result.get("data"), dict):
                        error_message = result["data"].get("error", "Unknown error")
                    push_fail_msg = f"QPMN returned success=false: {error_message}"
                    from_status, level = record_status_change(
                        order, OrderStatus.FAILED, "order_push_failed", push_fail_msg,
                    )
                    session.add(order)
                    session.commit()
                    enqueue_status_change_email(session, order, from_status, OrderStatus.FAILED, level, push_fail_msg)
                    _capture_push_alert("REJECTED", order_id, error_message=error_message)
                    logger.error(f"[Celery] Order {order_id} push failed: {result}")
                    logger.info(f"[Celery] Order {order_id} payload: {payload}")

            except httpx.TimeoutException:
                if retry_count < max_retries:
                    countdown = _exponential_backoff(base_delay, retry_count, max_delay)
                    order_data["_qpmn_retry_count"] = retry_count + 1
                    logger.warning(
                        f"[Celery] QPMN timeout for order {order_id} "
                        f"(attempt {retry_count + 1}/{max_retries}), retrying in {countdown}s"
                    )
                    if retry_count == 0:
                        _capture_push_alert("RETRY_TIMEOUT", order_id)
                    _append_order_log(
                        order, "order_push_timeout",
                        f"QPMN request timeout (attempt {retry_count + 1}/{max_retries}), retrying in {countdown}s",
                    )
                    session.add(order)
                    session.commit()
                    push_order.apply_async(args=[order_data], countdown=countdown)
                    return True
                else:
                    logger.error(
                        f"[Celery] QPMN timeout for order {order_id} "
                        f"after {max_retries} attempts, marking as FAILED"
                    )
                    _capture_push_alert("RETRY_EXHAUSTED_TIMEOUT", order_id, max_retries=max_retries)
                    _mark_order_failed(order_id, f"QPMN timeout after {max_retries} retries")
                    return False

            return True

    except Exception as e:
        logger.error(f"[Celery] Failed to publish order {order_id}: {e}", exc_info=True)
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("order_queue", QUEUE_ORDER_PUSHING)
            scope.set_tag("failure_type", "unexpected_exception")
            scope.set_tag("order_id", order_id)
            sentry_sdk.capture_exception(e)
        _mark_order_failed(order_id, str(e))
        return False


def _append_order_log(
    order: Order,
    action: str,
    message: str,
    worker: str = "celery_order_worker",
    level: str = NotificationLevel.INFO.value,
) -> None:
    """Thin wrapper over OrderService.append_log — the single order.logs
    write path (lazy import: services.order imports tasks.orders at module
    level for publish_order, so this cannot be a top-level import).
    """
    from app.services.order import order_service

    order_service.append_log(order, action, message, level=level, worker=worker)


def _cancelled_while_task_running(session: Session, order: Order, stage: str) -> bool:
    """Re-check the order's persisted status right before a background task
    writes a new status or dispatches notifications: the order may have been
    cancelled while this task was running (file processing, OMS address
    fetch, packing documents, the QPMN push call). CANCELLED is terminal — a
    background task must never revive a cancelled order.

    Reads the status with a scalar query (whose autoflush persists pending
    work) instead of ``session.refresh`` so nothing in-flight is discarded.
    Returns True (and logs) when the order is now CANCELLED — the caller
    must stop without writing a new status.
    """
    current_status = session.exec(
        select(Order.status).where(Order.order_id == order.order_id)
    ).first()
    if current_status == OrderStatus.CANCELLED:
        logger.warning(
            "[Celery] Order %s was cancelled while %s was running — stopping "
            "without writing a new status",
            order.order_id, stage,
        )
        return True
    return False


def _mark_order_failed(order_id: str, error_message: str):
    """Helper to mark an order as failed."""
    try:
        with Session(engine) as session:
            order = session.exec(
                select(Order).where(Order.order_id == order_id)
            ).first()
            if order:
                # CANCELLED is terminal — a background task's failure must
                # never move a cancelled order back into the retryable
                # FAILED state (and thereby the republish flow).
                if order.status == OrderStatus.CANCELLED:
                    logger.warning(
                        "[Celery] Order %s is cancelled — not marking it FAILED",
                        order_id,
                    )
                    return
                failed_msg = f"Processing failed: {error_message}"
                from_status, level = record_status_change(
                    order, OrderStatus.FAILED, "order_processing_failed", failed_msg,
                )
                session.add(order)
                session.commit()
                enqueue_status_change_email(session, order, from_status, OrderStatus.FAILED, level, failed_msg)
    except Exception as log_error:
        logger.error(f"[Celery] Failed to update order status to FAILED: {log_error}")
