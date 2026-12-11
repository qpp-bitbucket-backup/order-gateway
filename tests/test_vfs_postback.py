"""VFS status postbacks must echo VFS's own order id.

The gateway stores orders under the normalized main part of the
sourceOrderId (shipment suffix stripped at intake — see
``_strip_vfs_shipment_suffix`` / docs/SITEFLOW_SOURCE_ORDER_ID_RULES.md),
while the raw VFS submission (suffix intact, e.g.
``UAT202612011126220001_S1000008``) is preserved in
``order_data["sourceOrderId"]``. VFS keys orders by the id it originally
submitted, so postback payloads must use that raw value, falling back to
the stored column only when order_data lacks it (legacy rows).
"""
from unittest.mock import MagicMock, patch

from app.models.order import Order, OrderStatus
from app.services.vfs import _vfs_order_id, vfs_service

RAW_ID = "UAT202612011126220001_S1000008"
STORED_ID = "UAT202612011126220001"
POSTBACK_URL = "https://vfs.example/hook"


def _order(*, source_order_id, raw_source_order_id=None):
    order_data = {"postbackAddress": POSTBACK_URL}
    if raw_source_order_id is not None:
        order_data["sourceOrderId"] = raw_source_order_id
    return Order(
        order_id="ord-1",
        source_account="acct",
        source_order_id=source_order_id,
        order_data=order_data,
        status=OrderStatus.PRODUCED,
    )


class TestVfsOrderIdResolution:
    def test_prefers_raw_order_data_id(self):
        order = _order(source_order_id=STORED_ID, raw_source_order_id=RAW_ID)
        assert _vfs_order_id(order) == RAW_ID

    def test_falls_back_to_stored_column_when_missing(self):
        order = _order(source_order_id="LEGACY-1")
        assert _vfs_order_id(order) == "LEGACY-1"

    def test_empty_raw_value_falls_back(self):
        order = _order(source_order_id=STORED_ID, raw_source_order_id="")
        assert _vfs_order_id(order) == STORED_ID


class TestPostbackPayloadOrderId:
    def _capture_post(self, order, event_status, shipments=None):
        captured = {}
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"success": True}

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, json=None):
                captured["url"] = url
                captured["json"] = json
                return resp

        with patch("app.services.vfs.httpx.Client", _FakeClient):
            result = vfs_service.send_status_postback(
                order, event_status, shipments=shipments,
            )
        return result, captured

    def test_generic_payload_uses_raw_id(self):
        order = _order(source_order_id=STORED_ID, raw_source_order_id=RAW_ID)
        result, captured = self._capture_post(order, "produced")

        assert result["success"] is True
        assert result["request_payload"] == {
            "orderId": RAW_ID, "status": "produced",
        }
        assert captured["url"] == POSTBACK_URL
        assert captured["json"] == {"orderId": RAW_ID, "status": "produced"}

    def test_shipped_payload_uses_raw_id(self):
        order = _order(source_order_id=STORED_ID, raw_source_order_id=RAW_ID)
        order.creation_payload = {"shippingMethod": "standard"}
        result, captured = self._capture_post(order, "shipped", shipments=[{
            "shipDate": 1793867400500,
            "trackingNumber": "SF123",
            "trackingUrl": "https://track.example/SF123",
            "company": "SF",
        }])

        payload = captured["json"]
        assert result["success"] is True
        assert payload["orderId"] == RAW_ID
        assert payload["status"] == "shipped"
        assert payload["trackingNumber"] == "SF123"
        assert payload["carrier"]["code"] == "SF"
        assert payload["carrier"]["service"] == "standard"

    def test_fallback_to_stored_id_without_raw(self):
        order = _order(source_order_id="LEGACY-1")
        _, captured = self._capture_post(order, "produced")

        assert captured["json"] == {"orderId": "LEGACY-1", "status": "produced"}

    def test_missing_postback_address_skips_send(self):
        order = _order(source_order_id=STORED_ID, raw_source_order_id=RAW_ID)
        order.order_data = {}
        result = vfs_service.send_status_postback(order, "produced")

        assert result["success"] is False
        assert "postbackAddress not set" in result["message"]
