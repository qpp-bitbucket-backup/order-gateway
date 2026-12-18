"""VFS status postback ``orderId`` semantics.

The postback contract's ``orderId`` is the SiteFlow ``_id`` the gateway
returned to VFS in the create-order response — the gateway's internal
``order.order_id`` UUID (docs/examples/siteflow_data_examples.md: Order
Creation Response ``_id`` == Order Status Response ``orderId``). It is NOT
any sourceOrderId form (raw or normalized) — those are VFS's own
submission vocabulary.
"""
import json
from unittest.mock import MagicMock, patch

from app.models.order import Order, OrderStatus
from app.services.vfs import _vfs_order_id, vfs_service

STORED_ID = "UAT202612011126220001"
RAW_ID = "UAT202612011126220001_S1000008"
POSTBACK_URL = "https://vfs.example/hook"


def _order(*, order_id="ord-1", source_order_id=STORED_ID, raw_source_order_id=None):
    order_data = {"postbackAddress": POSTBACK_URL}
    if raw_source_order_id is not None:
        order_data["sourceOrderId"] = raw_source_order_id
    return Order(
        order_id=order_id,
        source_account="acct",
        source_order_id=source_order_id,
        order_data=order_data,
        status=OrderStatus.PRODUCED,
    )


class TestVfsOrderIdResolution:
    def test_returns_internal_order_id(self):
        order = _order(order_id="6a7b481e9d554ec5d53d63f6")
        assert _vfs_order_id(order) == "6a7b481e9d554ec5d53d63f6"

    def test_ignores_source_order_id_forms(self):
        # Neither the stored (normalized) id nor the raw order_data id is
        # what the postback contract's orderId refers to.
        order = _order(order_id="6a7b481e9d554ec5d53d63f6", raw_source_order_id=RAW_ID)
        assert _vfs_order_id(order) == "6a7b481e9d554ec5d53d63f6"


class TestPostbackPayloadOrderId:
    def _capture_post(self, order, event_status, shipments=None, payload_override=None, resp=None):
        captured = {}
        if resp is None:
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
                payload_override=payload_override,
            )
        return result, captured

    def test_generic_payload_uses_internal_order_id(self):
        order = _order(order_id="6a7b481e9d554ec5d53d63f6", raw_source_order_id=RAW_ID)
        result, captured = self._capture_post(order, "produced")

        assert result["success"] is True
        assert result["request_payload"] == {
            "orderId": "6a7b481e9d554ec5d53d63f6", "status": "produced",
        }
        assert captured["url"] == POSTBACK_URL
        assert captured["json"] == {"orderId": "6a7b481e9d554ec5d53d63f6", "status": "produced"}

    def test_shipped_payload_uses_internal_order_id(self):
        order = _order(order_id="6a7b481e9d554ec5d53d63f6", raw_source_order_id=RAW_ID)
        result, captured = self._capture_post(order, "shipped", shipments=[{
            "shipDate": 1793867400500,
            "trackingNumber": "SF123",
            "trackingUrl": "https://track.example/SF123",
            "company": "SF",
        }])

        payload = captured["json"]
        assert result["success"] is True
        assert payload["orderId"] == "6a7b481e9d554ec5d53d63f6"
        assert payload["status"] == "shipped"
        # No logistics on the VFS shipped postback: tracking fields are
        # always empty and carrier is omitted — even when the QPMN
        # package_shipped event carries them.
        assert payload["trackingNumber"] == ""
        assert payload["trackingUrl"] == ""
        assert "carrier" not in payload
        assert payload["shippedDate"] == "2026-11-05T08:30:00.500Z"

    def test_custom_payload_override_sent_verbatim(self):
        order = _order(order_id="6a7b481e9d554ec5d53d63f6")
        override = {
            "orderId": "6a7b481e9d554ec5d53d63f6",
            "status": "produced", "note": "custom",
        }
        result, captured = self._capture_post(
            order, "produced", payload_override=override,
        )

        assert result["success"] is True
        assert captured["json"] == override
        assert result["request_payload"] == override

    def test_http_200_with_empty_body_is_delivered(self):
        # The test VFS endpoint (triggerShipmentShipped.php) replies with
        # HTTP 200 and an empty body — response.json() raises, the postback
        # is still delivered at the HTTP level.
        order = _order(order_id="6a7b481e9d554ec5d53d63f6")
        resp = MagicMock()
        resp.status_code = 200
        resp.text = ""
        resp.json.side_effect = ValueError(
            "Expecting value: line 1 column 1 (char 0)"
        )
        result, _ = self._capture_post(order, "produced", resp=resp)

        assert result["success"] is True
        assert result["status_code"] == 200
        assert result["response"] is None
        assert result["request_payload"] == {
            "orderId": "6a7b481e9d554ec5d53d63f6", "status": "produced",
        }

    def test_http_200_with_non_json_text_body_is_delivered(self):
        order = _order(order_id="6a7b481e9d554ec5d53d63f6")
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "OK"
        resp.json.side_effect = ValueError("Expecting value: line 1 column 1 (char 0)")
        result, _ = self._capture_post(order, "produced", resp=resp)

        assert result["success"] is True
        assert result["status_code"] == 200
        assert result["response"] == "OK"

    def test_body_status_verdict_200_is_delivered(self):
        # The dedicated VFS webhook endpoint (triggerShipmentShipped.php)
        # answers {"status": <code>, "class": "alert-*", "message": ...}
        # with no "success" envelope — a 2xx body status means delivered.
        order = _order(order_id="6a7b481e9d554ec5d53d63f6")
        body = {
            "status": 200,
            "class": "alert-info",
            "message": "Shipment (398f963f-997c-4740-af91-59e23a5cb45a) updated successfully.",
        }
        resp = MagicMock()
        resp.status_code = 200
        resp.text = json.dumps(body)
        resp.json.return_value = body
        result, _ = self._capture_post(order, "shipped", resp=resp)

        assert result["success"] is True
        assert result["status_code"] == 200
        assert result["response"] == body

    def test_body_status_verdict_non_2xx_is_failure(self):
        order = _order(order_id="6a7b481e9d554ec5d53d63f6")
        body = {
            "status": 400,
            "class": "alert-danger",
            "message": "Shipment not found",
        }
        resp = MagicMock()
        resp.status_code = 200
        resp.text = json.dumps(body)
        resp.json.return_value = body
        result, _ = self._capture_post(order, "shipped", resp=resp)

        assert result["success"] is False
        assert result["message"] == "Shipment not found"
        assert result["response"] == body

    def test_missing_postback_address_skips_send(self):
        order = _order(order_id="6a7b481e9d554ec5d53d63f6", raw_source_order_id=RAW_ID)
        order.order_data = {}
        result = vfs_service.send_status_postback(order, "produced")

        assert result["success"] is False
        assert "postbackAddress not set" in result["message"]
        # Even on the early skip, the built body rides along so the notify
        # task overwrites the log's dispatch-time placeholder payload.
        assert result["request_payload"] == {
            "orderId": "6a7b481e9d554ec5d53d63f6",
            "status": "produced",
        }
