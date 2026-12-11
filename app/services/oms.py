"""OMS service for fetching order delivery/billing addresses."""
import json
import logging
from datetime import datetime, timezone
import httpx
from typing import Optional, List, Dict, Any, Tuple
from sqlmodel import Session, select

from app.core.config import settings
from app.core import hub4
from app.models.address import Address, AddressType
from app.models.client import Client
from app.models.order import Order

logger = logging.getLogger(__name__)


class OMSRetryableError(Exception):
    """Raised when OMS API returns a retryable error (503 / timeout)."""
    pass


def _to_oms_shipment(shipment: Dict[str, Any]) -> Dict[str, Any]:
    """Map a QPMN shipment (``app.schemas.webhook.QpmnWebhookShipment`` shape,
    ``company`` + epoch-ms ``shipDate``) to OMS API-002's ``shipments[]`` shape
    (``carrierName`` + ISO-8601 string ``shipDate``)."""
    ship_date = shipment.get("shipDate")
    ship_date_iso = None
    if ship_date is not None:
        ship_date_iso = (
            datetime.fromtimestamp(ship_date / 1000, tz=timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        )
    return {
        "trackingNumber": shipment.get("trackingNumber"),
        "carrierName": shipment.get("company"),
        "trackingUrl": shipment.get("trackingUrl"),
        "shipDate": ship_date_iso,
    }


def _strip_none_keys(obj: Any) -> Any:
    """Recursively drop dict keys whose value is None (JSON null).

    Same pruning rule as ``app.api.orders._strip_none``: the items echoed to
    OMS must not carry null-valued keys (OMS treats them as present-but-empty
    instead of absent).
    """
    if isinstance(obj, dict):
        return {k: _strip_none_keys(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_strip_none_keys(item) for item in obj]
    return obj


class OMSService:
    """Service for interacting with OMS API to retrieve address information."""

    def __init__(self):
        self.base_url = settings.OMS_API_URL.rstrip("/") if settings.OMS_API_URL else ""

    # ------------------------------------------------------------------
    # HUB4 transport
    # ------------------------------------------------------------------

    @staticmethod
    def _mock_fallback_enabled() -> bool:
        """DEBUG-only mock fallback: OMS calls first use the configured
        OMS_API_URL; when it fails to return correct data the call is retried
        against the mock server (OMS_MOCK_API_URL, signed with
        OMS_MOCK_APP_SECRET). Never enabled when DEBUG is off."""
        return (
            settings.DEBUG
            and bool(settings.OMS_MOCK_API_URL)
            and bool(settings.OMS_MOCK_APP_SECRET)
        )

    @staticmethod
    def _build_hub4_request(
        app_secret: str,
        payload: Dict[str, Any],
        method_name: str,
    ) -> Tuple[str, Dict[str, str]]:
        """Encrypt and sign *payload* for one HUB4 request.

        Returns ``(body_ciphertext, url_params)`` — the signed URL query
        params double as the request echo embedded in API-002 results (HUB4
        spec: the URL carries capital "Version", the signature uses lowercase
        "version").
        """
        body_ciphertext = hub4.aes_encrypt(
            json.dumps(payload, ensure_ascii=False),
            app_secret,
        )
        params = hub4.build_query_params(
            method_name=method_name,
            source_app=settings.OMS_SOURCE_APP,
            interface_type=settings.OMS_INTERFACE_TYPE,
        )
        sign = hub4.make_sign(params, body_ciphertext, app_secret)

        url_params: Dict[str, str] = {}
        for key, value in params.items():
            url_params["Version" if key == "version" else key] = value
        url_params["sign"] = sign
        return body_ciphertext, url_params

    @staticmethod
    def _post_hub4(
        base_url: str,
        body_ciphertext: str,
        url_params: Dict[str, str],
        log_label: str,
        order_id: str,
    ) -> httpx.Response:
        """POST one signed HUB4 request and return the raw response.

        Timeouts raise OMSRetryableError (retryable by the Celery tasks);
        every other transport error propagates as the underlying httpx
        exception.
        """
        logger.info("[OMS] POST %s", log_label)
        try:
            with httpx.Client(timeout=30.0, follow_redirects=True) as client:
                return client.post(
                    base_url,
                    params=url_params,
                    content=body_ciphertext,
                    headers={
                        "Content-Type": "application/json;charset=UTF-8",
                        "Accept": "application/json",
                    },
                )
        except httpx.TimeoutException:
            logger.warning("[OMS] %s timeout", log_label)
            raise OMSRetryableError(f"OMS API timeout for order {order_id}")

    def fetch_order_addresses(
        self,
        order_id: str,
        session: Session,
        store_id: Optional[str] = None,
    ) -> dict:
        """
        Call OMS API to get delivery and billing addresses for an order,
        then persist them into the addresses table.

        Args:
            order_id: The order ID to look up in OMS.
            session: Active database session.
            store_id: Optional store ID used to resolve the client's
                ``default_recipient_email`` — filled in whenever the OMS
                delivery/billing address comes back without an email.

        Returns:
            A dict with keys ``delivery`` and ``billing``, each containing
            the corresponding ``Address`` model instance (or ``None``).

        Note:
            In DEBUG mode (with OMS_MOCK_API_URL configured) the configured
            OMS_API_URL is called first; when it does not return correct data
            the mock server is used instead (see ``_post_addresses_mock_fallback``).
        """
        if not self.base_url:
            logger.warning("[OMS] OMS_API_URL is not configured – skipping address fetch.")
            return {"delivery": None, "billing": None}

        default_email = self._resolve_default_recipient_email(session, store_id)

        payload = {"orderNo": order_id}

        # DEBUG mode: call the configured OMS_API_URL first and fall back to
        # the mock server when it does not return correct data.
        if self._mock_fallback_enabled():
            body = self._post_addresses_mock_fallback(payload, order_id)
            if body is None:
                return {"delivery": None, "billing": None}
        else:
            body_ciphertext, url_params = self._build_hub4_request(
                settings.OMS_APP_SECRET, payload, settings.OMS_ADDRESS_METHOD_NAME
            )
            response = self._post_hub4(
                self.base_url,
                body_ciphertext,
                url_params,
                f"API-001 orderNo={order_id}",
                order_id,
            )
            if response.status_code in (503, 504):
                logger.warning("[OMS] API-001 returned %s for order %s", response.status_code, order_id)
                raise OMSRetryableError(f"OMS API returned {response.status_code} for order {order_id}")

            response.raise_for_status()
            body = response.json()
        result = {"delivery": None, "billing": None}
        try:
            if not body.get("success"):
                logger.warning("[OMS] API returned success=false for order %s: %s", order_id, body)
                return result

            data = body.get("data", {})

            # Remove existing addresses for this order to avoid duplicates
            existing = session.exec(
                select(Address).where(Address.order_id == order_id)
            ).all()
            for addr in existing:
                session.delete(addr)

            # Persist delivery address
            delivery_data = data.get("deliveryAddress")
            if delivery_data:
                delivery_addr = self._map_to_address(
                    delivery_data, order_id, AddressType.DELIVERY, default_email=default_email
                )
                session.add(delivery_addr)
                result["delivery"] = delivery_addr

            # Persist billing address
            billing_data = data.get("billingAddress")
            if billing_data:
                billing_addr = self._map_to_address(
                    billing_data, order_id, AddressType.BILLING, default_email=default_email
                )
                session.add(billing_addr)
                result["billing"] = billing_addr

            session.commit()
            logger.info("[OMS] Addresses saved for order %s", order_id)

        except Exception as exc:
            logger.error("[OMS] Failed to fetch addresses for order %s: %s", order_id, exc)

        return result

    def _post_addresses_mock_fallback(
        self,
        payload: Dict[str, Any],
        order_id: str,
    ) -> Optional[Dict[str, Any]]:
        """POST API-001 (DEBUG-only mock fallback).

        Tries the configured OMS_API_URL first; when that call fails
        (network error, HTTP error, invalid JSON) or does not return usable
        data (success=false / no delivery or billing address), retries
        against the mock server configured via OMS_MOCK_API_URL. Returns the
        response body of the first successful target, or ``None`` when both
        fail (the caller then treats the fetch as failed).
        """
        targets = (
            ("primary", self.base_url, settings.OMS_APP_SECRET),
            ("mock", settings.OMS_MOCK_API_URL, settings.OMS_MOCK_APP_SECRET),
        )
        last_reason = "no attempt made"
        for name, url, secret in targets:
            body_ciphertext, url_params = self._build_hub4_request(
                secret, payload, settings.OMS_ADDRESS_METHOD_NAME
            )
            try:
                response = self._post_hub4(
                    url,
                    body_ciphertext,
                    url_params,
                    f"API-001 ({name}) orderNo={order_id}",
                    order_id,
                )
                body = response.json()
            except (OMSRetryableError, httpx.HTTPError, ValueError) as exc:
                last_reason = f"{name}: {exc}"
                logger.warning(
                    "[OMS] API-001 %s call failed for order %s: %s",
                    name, order_id, exc,
                )
                continue
            data = body.get("data") or {}
            if body.get("success") and (
                data.get("deliveryAddress") or data.get("billingAddress")
            ):
                if name == "mock":
                    logger.info(
                        "[OMS] API-001 answered by mock server for order %s", order_id
                    )
                return body
            last_reason = f"{name}: no usable data ({body})"
            logger.warning(
                "[OMS] API-001 %s returned no usable data for order %s: %s",
                name, order_id, body,
            )
        logger.error(
            "[OMS] API-001 failed for order %s on primary and mock: %s",
            order_id, last_reason,
        )
        return None

    @staticmethod
    def _return_shipment_from_logs(order: Order) -> Optional[Dict[str, Any]]:
        """Build the return shipment (QPMN-webhook shape: company + epoch-ms
        shipDate) from the order's ``order_return_requested`` log entry —
        the return request OMS originally submitted. trackingNumber /
        carrierName / trackingUrl come from the stored ``return_request``,
        shipDate is the log entry's timestamp. Returns None when no entry
        carries a tracking number."""
        for entry in reversed(order.logs or []):
            if entry.get("action") != "order_return_requested":
                continue
            rr = entry.get("return_request") or {}
            tracking = rr.get("trackingNumber")
            if not tracking:
                return None
            ship_date_ms = None
            try:
                ts = datetime.fromisoformat(
                    str(entry.get("timestamp")).replace("Z", "+00:00")
                )
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                ship_date_ms = int(ts.timestamp() * 1000)
            except (ValueError, TypeError):
                ship_date_ms = None
            return {
                "trackingNumber": tracking,
                "company": rr.get("carrierName"),
                "trackingUrl": rr.get("trackingUrl"),
                "shipDate": ship_date_ms,
            }
        return None

    def update_order_status(
        self,
        order: Order,
        event_status: str,
        status_desc: Optional[str] = None,
        shipments: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Call OMS API-002 to notify an order status update.

        Builds the HUB4-encrypted business payload, signs it, POSTs to the
        OMS endpoint and decrypts the response.

        Args:
            order: The order model instance (OMS tracks statuses by the bare
                order number with the parallel suffix intact — e.g. the
                parallel card ``CN-db98038c-UAT...-2_S1305500`` is reported
                as ``UAT...-2_S1305500`` via ``oms_notification_order_no``;
                ``order.order_data["items"]`` is echoed as ``orderItems``).
            event_status: External status code (e.g. ``printed``, ``shipped``).
            status_desc: Human-readable status description (defaults to event_status).
            shipments: Optional list of shipment dicts (trackingNumber/carrierName/shipDate).

        Returns:
            ``{"success": True/False, ...}``.  Non-retryable failures (4xx,
            business errors, unconfigured URL) return ``success=False``;
            transient failures (5xx, network) raise so the caller can retry.
        """
        if not self.base_url:
            logger.warning("[OMS] OMS_API_URL is not configured – skipping status update.")
            return {"success": False, "message": "OMS_API_URL not configured"}

        # OMS keys statuses by the bare order number (never the gateway's
        # internal order_id, nor the VFS-prefixed source_order_id) — strip
        # the VFS store prefix; a PARALLEL CARD keeps its {version}_S{shipping}
        # suffix (OMS tracks parallel-card statuses under the suffixed
        # number, unlike address fetches which share the base's bare
        # number). Lazy import: services.order imports this module at load
        # time.
        from app.services.order import oms_notification_order_no

        order_no = oms_notification_order_no(order.source_order_id)

        # Return-completion pushes carry the return shipment OMS originally
        # submitted with its return request (order log entry
        # "order_return_requested"): trackingNumber / carrierName /
        # trackingUrl from the stored request, shipDate = that log entry's
        # timestamp. Prepend unless the caller already passed a shipment
        # with the same tracking number.
        if event_status == "returncompleted":
            return_shipment = self._return_shipment_from_logs(order)
            existing_tracking = {s.get("trackingNumber") for s in (shipments or [])}
            if return_shipment and return_shipment["trackingNumber"] not in existing_tracking:
                shipments = [return_shipment] + list(shipments or [])

        payload = {
            "orderNo": order_no,
            "status": event_status,
            "statusDesc": status_desc or event_status,
            "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
            # Echo the order's items (from the order table's order_data) so OMS
            # can correlate the status push with the per-item data it expects.
            # Null-valued keys inside each item are pruned before sending.
            "orderItems": _strip_none_keys((order.order_data or {}).get("items") or []),
            "shipments": [_to_oms_shipment(s) for s in shipments] if shipments else [],
        }

        # DEBUG mode: push to the configured OMS_API_URL first and fall back
        # to the mock server when it does not return correct data.
        if self._mock_fallback_enabled():
            return self._update_status_mock_fallback(order, event_status, payload)

        return self._post_status(
            self.base_url, settings.OMS_APP_SECRET, order, event_status, payload
        )

    def _post_status(
        self,
        base_url: str,
        app_secret: str,
        order: Order,
        event_status: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """POST one API-002 status update (HUB4 transport).

        4xx / business failures return ``{"success": False, ...}``; transport
        failures and 5xx raise so the Celery task can retry.
        """
        body_ciphertext, url_params = self._build_hub4_request(
            app_secret, payload, settings.OMS_STATUS_METHOD_NAME
        )

        request_headers = {
            "Content-Type": "application/json;charset=UTF-8",
            "Accept": "application/json",
            **url_params,
        }

        # DEBUG: dump the full request (URL, signed params, plaintext business
        # payload and the AES ciphertext actually sent) before the call.
        if settings.DEBUG:
            logger.info(
                "[OMS][DEBUG] API-002 request\nURL: %s\n"
                "params: %s\npayload: %s",
                base_url,
                json.dumps(url_params, ensure_ascii=False),
                json.dumps(payload, ensure_ascii=False, default=str)
            )

        response = self._post_hub4(
            base_url,
            body_ciphertext,
            url_params,
            f"API-002 status={event_status} orderNo={order.order_id}",
            order.order_id,
        )

        # DEBUG: dump the raw response alongside the request above.
        if settings.DEBUG:
            logger.info(
                "[OMS][DEBUG] API-002 response\nstatus_code: %s\nbody: %s",
                response.status_code,
                response.text,
            )

        # 4xx — business error, do not retry.
        if 400 <= response.status_code < 500:
            logger.warning(
                "[OMS] API-002 returned %s for order %s: %s",
                response.status_code,
                order.order_id,
                response.text,
            )
            try:
                error_body = response.json()
            except ValueError:
                error_body = {}
            return {
                "success": False,
                "message": error_body.get("errorMsg", f"HTTP {response.status_code}"),
                "error_code": error_body.get("errorCode"),
                "status_code": response.status_code,
                "request_headers": request_headers,
                "request_payload": payload,
            }

        # 5xx / network — raise so the Celery task can retry.
        response.raise_for_status()

        body = response.json()

        if not body.get("success"):
            logger.warning(
                "[OMS] API-002 returned success=false for order %s: %s",
                order.order_id,
                body,
            )
            return {
                "success": False,
                "message": body.get("errorMsg", "OMS returned success=false"),
                "error_code": body.get("errorCode"),
                "request_headers": request_headers,
                "request_payload": payload,
            }

        logger.info("[OMS] Status update acknowledged for order %s -> %s", order.order_id, event_status)
        return {
            "success": True,
            "status_code": response.status_code,
            "response": body,
            "request_headers": request_headers,
            "request_payload": payload,
        }

    def _update_status_mock_fallback(
        self,
        order: Order,
        event_status: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """POST API-002 (DEBUG-only mock fallback).

        Tries the configured OMS_API_URL first; when that call fails (network
        error, HTTP error) or does not report success, retries the push
        against the mock server configured via OMS_MOCK_API_URL. Returns the
        first successful target's result, or a failure dict when both fail.
        """
        targets = (
            ("primary", self.base_url, settings.OMS_APP_SECRET),
            ("mock", settings.OMS_MOCK_API_URL, settings.OMS_MOCK_APP_SECRET),
        )
        last_reason = "no attempt made"
        for name, url, secret in targets:
            try:
                result = self._post_status(url, secret, order, event_status, payload)
            except (OMSRetryableError, httpx.HTTPError, ValueError) as exc:
                last_reason = f"{name}: {exc}"
                logger.warning(
                    "[OMS] API-002 %s call failed for order %s: %s",
                    name, order.order_id, exc,
                )
                continue
            if result.get("success"):
                if name == "mock":
                    logger.info(
                        "[OMS] API-002 answered by mock server for order %s",
                        order.order_id,
                    )
                return result
            last_reason = f"{name}: {result.get('message')}"
        logger.error(
            "[OMS] API-002 failed for order %s on primary and mock: %s",
            order.order_id, last_reason,
        )
        return {
            "success": False,
            "message": f"OMS primary and mock both failed: {last_reason}",
            "request_payload": payload,
        }

    @staticmethod
    def _resolve_default_recipient_email(
        session: Session, store_id: Optional[str]
    ) -> Optional[str]:
        """Look up the client's default recipient email for *store_id*.

        OMS address payloads do not always carry an email; when the client
        (store) has one configured it is used as the fallback for both
        delivery and billing addresses.

        The fallback is a convenience only — a failed lookup (e.g. schema
        drift before the migration ran) degrades to ``None`` so the address
        fetch itself keeps working.
        """
        if not store_id:
            return None
        try:
            client = session.exec(
                select(Client).where(Client.store_id == store_id)
            ).first()
        except Exception as exc:
            logger.warning(
                "[OMS] Failed to resolve default recipient email for store %s: %s",
                store_id,
                exc,
            )
            return None
        return client.default_recipient_email if client else None

    @staticmethod
    def _map_to_address(
        data: dict,
        order_id: str,
        address_type: AddressType,
        default_email: Optional[str] = None,
    ) -> Address:
        """Map an OMS API address dict to an Address model.

        When the OMS address has no email and a *default_email* fallback is
        given, it is stored on the Address instead.
        """
        return Address(
            country=data.get("country"),
            state=data.get("state"),
            city=data.get("city"),
            address1=data.get("address1"),
            address2=data.get("address2"),
            postcode=data.get("postcode"),
            first_name=data.get("firstName"),
            last_name=data.get("lastName"),
            phone=data.get("phone"),
            mobile=data.get("mobile"),
            email=data.get("email") or default_email,
            company=data.get("company"),
            order_id=order_id,
            type=address_type,
        )


oms_service = OMSService()
