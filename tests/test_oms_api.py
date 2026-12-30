"""Unit tests for the OMS cancel / return APIs (app/api/oms.py).

TestClient wired to a fresh in-memory DB with the OMS auth dependency
stubbed — the endpoint logic under test is the sourceOrderId lookup
branches, idempotency, error mapping and the inbound webhook_logs audit;
the QPMN-facing service calls are patched at the oms_api import site.
"""
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api import oms as oms_api
from app.core.auth_oms import verify_oms_auth
from app.core.database import get_session
from app.main import app
from app.models.order import Order, OrderStatus
from app.models.order_cancel_record import OrderCancelRecord
from app.models.webhook_log import WebhookDirection, WebhookLog, WebhookProcessStatus
from app.services.order import (
    OrderNotCancellableError,
    OrderNotReturnableError,
    QPMNCancelError,
    QPMNReturnError,
)


@pytest.fixture(name="client_session")
def client_session_fixture():
    """TestClient wired to a fresh in-memory DB, OMS auth stubbed.

    StaticPool + check_same_thread=False keeps every thread (the TestClient
    portal thread included) on the same in-memory connection, so the tables
    created here are visible to request handlers.
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        app.dependency_overrides[get_session] = lambda: session
        app.dependency_overrides[verify_oms_auth] = lambda: "test-oms-key"
        # The lifespan's create_db_and_tables() targets the real MySQL
        # engine; the tables already exist on the in-memory engine above, so
        # stub it out — keeps the whole test DB-free for CI runners.
        with patch("app.main.create_db_and_tables", lambda: None), TestClient(app) as client:
            yield client, session
        app.dependency_overrides.clear()


def _add_order(
    session,
    *,
    order_id,
    source_order_id,
    status,
    store_id="store-1",
    active=True,
):
    order = Order(
        order_id=order_id,
        source_account="oms-test-account",
        source_order_id=source_order_id,
        status=status,
        store_id=store_id,
        store_order_id=f"qpmn-{order_id}",
        is_active=active,
    )
    session.add(order)
    session.commit()
    return order


def _oms_audit_logs(session):
    return list(
        session.exec(select(WebhookLog).where(WebhookLog.source == "OMS")).all()
    )


RETURN_BODY = {
    "reason": "damaged in transit",
    "trackingNumber": "1Z999AA10123456784",
    "carrierName": "FedEx",
}


# ---------------------------------------------------------------------------
# POST /api/oms/order/{source_order_id}/cancel
# ---------------------------------------------------------------------------

class TestOMSCancelOrder:
    def test_missing_order_is_deferred(self, client_session):
        client, session = client_session
        resp = client.post("/api/oms/order/NOPE-1/cancel", json={"reason": "test"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["order_id"] is None
        assert "recorded" in body["message"]
        # The accepted deferred cancellation is still audited (as processed).
        logs = _oms_audit_logs(session)
        assert len(logs) == 1
        assert logs[0].direction == WebhookDirection.INBOUND
        assert logs[0].process_status == WebhookProcessStatus.PROCESSED

    def test_ambiguous_source_order_id_returns_candidates(self, client_session):
        client, session = client_session
        _add_order(session, order_id="ord-a", source_order_id="DUP-1",
                   status=OrderStatus.PENDING, store_id="store-1")
        _add_order(session, order_id="ord-b", source_order_id="DUP-1",
                   status=OrderStatus.SHIPPED, store_id="store-2")

        with patch.object(oms_api.order_service, "cancel_order") as cancel_mock:
            resp = client.post("/api/oms/order/DUP-1/cancel")

        assert resp.status_code == 409
        body = resp.json()
        assert body["error"]["name"] == "Conflict"
        candidates = body["error"]["candidates"]
        assert {c["order_id"] for c in candidates} == {"ord-a", "ord-b"}
        assert {c["store_id"] for c in candidates} == {"store-1", "store-2"}
        cancel_mock.assert_not_called()

    def test_inactive_orders_are_ignored(self, client_session):
        client, session = client_session
        _add_order(session, order_id="ord-dead", source_order_id="GONE-1",
                   status=OrderStatus.PENDING, active=False)
        resp = client.post("/api/oms/order/GONE-1/cancel")
        # Soft-deleted orders are invisible to the lookup, so the request
        # falls through to the deferred-cancel path (200) like any missing
        # order instead of cancelling the dead row.
        assert resp.status_code == 200

    def test_cancelled_predecessor_is_excluded_on_redelivery(self, client_session):
        # A redelivered sourceOrderId: the cancelled predecessor is not a
        # live candidate, so the cancel lands on the successor instead of
        # being rejected 409 "multiple active orders".
        client, session = client_session
        _add_order(session, order_id="ord-old", source_order_id="REDEL-1",
                   status=OrderStatus.CANCELLED)
        _add_order(session, order_id="ord-new", source_order_id="REDEL-1",
                   status=OrderStatus.PROCESSING)

        def _fake_cancel(session_arg, order, initiated_by=None):
            assert order.order_id == "ord-new"
            order.status = OrderStatus.CANCELLED
            return order

        with patch.object(oms_api.order_service, "cancel_order", side_effect=_fake_cancel):
            resp = client.post("/api/oms/order/REDEL-1/cancel", json={"reason": "redo"})

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["order_id"] == "ord-new"
        assert body["status"] == "cancelled"

    def test_already_cancelled_is_idempotent(self, client_session):
        client, session = client_session
        order = _add_order(session, order_id="ord-c", source_order_id="DONE-1",
                           status=OrderStatus.CANCELLED)
        with patch.object(oms_api.order_service, "cancel_order") as cancel_mock:
            resp = client.post("/api/oms/order/DONE-1/cancel", json={"reason": "retry"})

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["message"] == "Order already cancelled"
        assert body["status"] == "cancelled"
        assert body["order_id"] == order.order_id
        cancel_mock.assert_not_called()
        # No deferred-cancel row either: a pending record would auto-cancel
        # a future redelivery of the same sourceOrderId.
        assert session.exec(select(OrderCancelRecord)).all() == []

    def test_not_cancellable_maps_to_409(self, client_session):
        client, session = client_session
        _add_order(session, order_id="ord-x", source_order_id="PRINT-1",
                   status=OrderStatus.PRINTREADY)
        with patch.object(
            oms_api.order_service, "cancel_order",
            side_effect=OrderNotCancellableError("nope"),
        ):
            resp = client.post("/api/oms/order/PRINT-1/cancel")
        assert resp.status_code == 409
        assert resp.json()["error"]["name"] == "Conflict"

    def test_qpmn_failure_maps_to_404(self, client_session):
        client, session = client_session
        _add_order(session, order_id="ord-y", source_order_id="QPMN-FAIL-1",
                   status=OrderStatus.PENDING)
        with patch.object(
            oms_api.order_service, "cancel_order",
            side_effect=QPMNCancelError("QPMN cancel API failed (HTTP 500): boom"),
        ):
            resp = client.post("/api/oms/order/QPMN-FAIL-1/cancel")
        assert resp.status_code == 404
        assert resp.json()["error"]["name"] == "NotFound"

    def test_happy_path_cancels_and_audits(self, client_session):
        client, session = client_session
        _add_order(session, order_id="ord-ok", source_order_id="OK-1",
                   status=OrderStatus.PENDING)

        def _fake_cancel(session_arg, order, initiated_by=None):
            order.status = OrderStatus.CANCELLED
            return order

        with patch.object(oms_api.order_service, "cancel_order", side_effect=_fake_cancel):
            resp = client.post("/api/oms/order/OK-1/cancel", json={"reason": "customer request"})

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["status"] == "cancelled"
        assert body["order_id"] == "ord-ok"
        assert body["source_order_id"] == "OK-1"

        # Inbound OMS request audited with the outcome and order linkage.
        logs = _oms_audit_logs(session)
        assert len(logs) == 1
        log = logs[0]
        assert log.direction == WebhookDirection.INBOUND
        assert log.process_status == WebhookProcessStatus.PROCESSED
        assert log.order_id == "ord-ok"
        assert log.store_order_id == "qpmn-ord-ok"
        assert log.event_status == "cancelled"
        assert log.payload["request"]["reason"] == "customer request"

        # The OMS-reported reason lands in the order's own logs.
        order = session.exec(select(Order).where(Order.order_id == "ord-ok")).one()
        actions = [entry["action"] for entry in (order.logs or [])]
        assert "oms_cancel_requested" in actions


# ---------------------------------------------------------------------------
# POST /api/oms/order/{source_order_id}/return
# ---------------------------------------------------------------------------

class TestOMSReturnOrder:
    def test_not_found(self, client_session):
        client, session = client_session
        resp = client.post("/api/oms/order/NOPE-1/return", json=RETURN_BODY)
        assert resp.status_code == 404
        assert resp.json()["error"]["name"] == "NotFound"

    def test_cancelled_predecessor_is_excluded_on_redelivery(self, client_session):
        # Redelivered sourceOrderId: the return targets the live successor,
        # not the cancelled predecessor.
        client, session = client_session
        _add_order(session, order_id="ord-old2", source_order_id="REDEL-2",
                   status=OrderStatus.CANCELLED)
        _add_order(session, order_id="ord-new2", source_order_id="REDEL-2",
                   status=OrderStatus.SHIPPED)

        def _fake_return(session_arg, order, return_payload):
            assert order.order_id == "ord-new2"
            order.status = OrderStatus.RETURNING
            return order

        with patch.object(oms_api.order_service, "return_order", side_effect=_fake_return):
            resp = client.post("/api/oms/order/REDEL-2/return", json=RETURN_BODY)

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["order_id"] == "ord-new2"
        assert body["status"] == "returning"

    def test_only_cancelled_order_is_not_found(self, client_session):
        # Cancelled orders are not live: a return for an id whose only order
        # is cancelled reports "no active order" (404), not "not returnable".
        client, session = client_session
        _add_order(session, order_id="ord-cx", source_order_id="ONLYC-1",
                   status=OrderStatus.CANCELLED)
        resp = client.post("/api/oms/order/ONLYC-1/return", json=RETURN_BODY)
        assert resp.status_code == 404
        assert resp.json()["error"]["name"] == "NotFound"

    def test_reason_is_required(self, client_session):
        client, _ = client_session
        body = dict(RETURN_BODY)
        del body["reason"]
        resp = client.post("/api/oms/order/SOME-1/return", json=body)
        assert resp.status_code == 422

    def test_ambiguous_source_order_id_returns_candidates(self, client_session):
        client, session = client_session
        _add_order(session, order_id="ord-a2", source_order_id="DUP-2",
                   status=OrderStatus.SHIPPED, store_id="store-1")
        _add_order(session, order_id="ord-b2", source_order_id="DUP-2",
                   status=OrderStatus.SHIPPED, store_id="store-2")
        with patch.object(oms_api.order_service, "return_order") as return_mock:
            resp = client.post("/api/oms/order/DUP-2/return", json=RETURN_BODY)
        assert resp.status_code == 409
        assert len(resp.json()["error"]["candidates"]) == 2
        return_mock.assert_not_called()

    def test_not_shipped_maps_to_409(self, client_session):
        client, session = client_session
        _add_order(session, order_id="ord-p", source_order_id="PEND-1",
                   status=OrderStatus.PENDING)
        with patch.object(
            oms_api.order_service, "return_order",
            side_effect=OrderNotReturnableError(
                "Cannot return order with status 'pending'. Only shipped orders can be returned."
            ),
        ):
            resp = client.post("/api/oms/order/PEND-1/return", json=RETURN_BODY)
        assert resp.status_code == 409
        assert "Only shipped orders can be returned" in resp.json()["error"]["message"]

    def test_qpmn_failure_maps_to_404_and_audits_failure(self, client_session):
        client, session = client_session
        _add_order(session, order_id="ord-q", source_order_id="QPMN-RET-FAIL",
                   status=OrderStatus.SHIPPED)
        with patch.object(
            oms_api.order_service, "return_order",
            side_effect=QPMNReturnError("QPMN return API failed (HTTP 500): boom"),
        ):
            resp = client.post("/api/oms/order/QPMN-RET-FAIL/return", json=RETURN_BODY)
        assert resp.status_code == 404
        assert resp.json()["error"]["name"] == "NotFound"
        logs = _oms_audit_logs(session)
        assert logs[0].process_status == WebhookProcessStatus.FAILED

    def test_returning_is_idempotent(self, client_session):
        client, session = client_session
        _add_order(session, order_id="ord-r1", source_order_id="RETD-1",
                   status=OrderStatus.RETURNING)
        with patch.object(oms_api.order_service, "return_order") as return_mock:
            resp = client.post("/api/oms/order/RETD-1/return", json=RETURN_BODY)
        assert resp.status_code == 200
        body = resp.json()
        assert body["message"] == "Order return already requested"
        assert body["status"] == "returning"
        return_mock.assert_not_called()

    def test_return_completed_is_idempotent(self, client_session):
        client, session = client_session
        _add_order(session, order_id="ord-r2", source_order_id="RETD-2",
                   status=OrderStatus.RETURN_COMPLETED)
        with patch.object(oms_api.order_service, "return_order") as return_mock:
            resp = client.post("/api/oms/order/RETD-2/return", json=RETURN_BODY)
        assert resp.status_code == 200
        assert resp.json()["status"] == "returncompleted"
        return_mock.assert_not_called()

    def test_happy_path_returns_order_and_audits(self, client_session):
        client, session = client_session
        _add_order(session, order_id="ord-rt", source_order_id="RET-OK-1",
                   status=OrderStatus.SHIPPED)
        captured = {}

        def _fake_return(session_arg, order, return_payload):
            captured["payload"] = return_payload
            order.status = OrderStatus.RETURNING
            return order

        with patch.object(oms_api.order_service, "return_order", side_effect=_fake_return):
            resp = client.post("/api/oms/order/RET-OK-1/return", json=RETURN_BODY)

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["status"] == "returning"
        assert body["order_id"] == "ord-rt"

        # The full OMS return payload (incl. logistics fields) reaches the
        # service layer, with isFullReturn defaulting to true.
        assert captured["payload"]["reason"] == "damaged in transit"
        assert captured["payload"]["isFullReturn"] is True
        assert captured["payload"]["trackingNumber"] == "1Z999AA10123456784"
        assert captured["payload"]["carrierName"] == "FedEx"

        logs = _oms_audit_logs(session)
        assert len(logs) == 1
        assert logs[0].process_status == WebhookProcessStatus.PROCESSED
        assert logs[0].event_status == "returning"
        assert logs[0].order_id == "ord-rt"

    def test_partial_return_without_items_is_rejected(self, client_session):
        client, _ = client_session
        body = {**RETURN_BODY, "isFullReturn": False}
        resp = client.post("/api/oms/order/PART-1/return", json=body)
        assert resp.status_code == 422
        # OMS endpoints keep FastAPI's default validation-error shape.
        messages = [e["msg"] for e in resp.json()["detail"]]
        assert any("isFullReturn" in msg for msg in messages)

    def test_partial_return_item_quantity_must_be_positive(self, client_session):
        client, _ = client_session
        body = {
            **RETURN_BODY,
            "isFullReturn": False,
            "items": [{"sku": "PC-123", "quantity": 0}],
        }
        resp = client.post("/api/oms/order/PART-2/return", json=body)
        assert resp.status_code == 422

    def test_partial_return_with_items_is_blocked_422(self, client_session):
        """Temporary block (2026-12): a well-formed partial return passes
        schema validation but is rejected by the endpoint guard with 422
        before any lookup or return_order call — only full returns
        (isFullReturn=true, the default) are accepted for now."""
        client, session = client_session
        _add_order(session, order_id="ord-pr", source_order_id="PART-3",
                   status=OrderStatus.SHIPPED)

        def _fail(*a, **kw):
            raise AssertionError("return_order called for a partial return")

        body = {
            **RETURN_BODY,
            "isFullReturn": False,
            "items": [
                {"sku": "PC-123", "quantity": 2},
                {"sku": "PC-456", "quantity": 1},
            ],
        }
        with patch.object(oms_api.order_service, "return_order", side_effect=_fail):
            resp = client.post("/api/oms/order/PART-3/return", json=body)

        assert resp.status_code == 422
        body_json = resp.json()
        assert body_json["success"] is False
        error = body_json["error"]
        assert error["code"] == 422
        assert "temporarily not supported" in error["message"]
        assert "isFullReturn" in error["message"]
        # the order was never touched
        session.expire_all()
        order = session.exec(
            select(Order).where(Order.order_id == "ord-pr")
        ).first()
        assert order.status == OrderStatus.SHIPPED


# ---------------------------------------------------------------------------
# Auth wiring: the OMS endpoints must be guarded by verify_oms_auth
# ---------------------------------------------------------------------------

class TestOMSAuthWiring:
    def test_missing_credentials_rejected(self, client_session):
        client, _ = client_session
        # Drop the auth override: the real verify_oms_auth runs and rejects
        # the unsigned request with 401.
        app.dependency_overrides.pop(verify_oms_auth, None)
        try:
            resp = client.post("/api/oms/order/ANY-1/cancel")
        finally:
            app.dependency_overrides[verify_oms_auth] = lambda: "test-oms-key"
        assert resp.status_code == 401


class TestReturnShipmentFromLogs:
    """returncompleted pushes derive the return shipment from the order's
    order_return_requested log entry (app/services/oms.py)."""

    def _order_with_logs(self, logs):
        return Order(order_id="ord-r", source_account="qpmn",
                     source_order_id="SO-R", logs=logs)

    def test_builds_shipment_from_latest_return_request(self):
        order = self._order_with_logs([
            {"timestamp": "2026-11-01T10:00:00+00:00", "action": "order_shipped",
             "message": "shipped", "level": "info"},
            {"timestamp": "2026-11-05T08:30:00.500000+00:00",
             "action": "order_return_requested",
             "message": "Order return requested by OMS", "level": "warning",
             "return_request": {"reason": "damaged", "isFullReturn": True,
                                "trackingNumber": "SF213123212",
                                "carrierName": "SF",
                                "trackingUrl": "https://hk.sf-express.com/hk/tc/waybill/waybill-detail/SF213123212"}},
        ])
        from app.services.oms import oms_service
        assert oms_service._return_shipment_from_logs(order) == {
            "trackingNumber": "SF213123212",
            "company": "SF",
            "trackingUrl": "https://hk.sf-express.com/hk/tc/waybill/waybill-detail/SF213123212",
            # epoch ms of the log entry's timestamp
            "shipDate": 1793867400500,
        }

    def test_no_tracking_number_returns_none(self):
        order = self._order_with_logs([
            {"timestamp": "2026-11-05T08:30:00+00:00",
             "action": "order_return_requested", "message": "x", "level": "warning",
             "return_request": {"reason": "damaged"}},
        ])
        from app.services.oms import oms_service
        assert oms_service._return_shipment_from_logs(order) is None

    def test_no_log_entries_returns_none(self):
        from app.services.oms import oms_service
        assert oms_service._return_shipment_from_logs(self._order_with_logs([])) is None


class TestReturnOrderNotifiesOmsOnly:
    """Service-level: the RETURNING transition dispatches an outbound
    notification to OMS only (AIO QP-TC-698 — OMS expects the async status
    event even though it initiated the return). VFS is never notified of
    RETURNING/RETURN_COMPLETED, same rule as the QPMN webhook handler."""

    def test_returning_dispatches_oms_only(self):
        from unittest.mock import MagicMock
        from app.services.order import order_service

        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(engine)
        with Session(engine) as session:
            order = Order(
                order_id="ord-rn", source_account="qpmn",
                source_order_id="RET-NOTIFY-1", status=OrderStatus.SHIPPED,
                store_id="527017773", store_order_id="25875",
            )
            session.add(order)
            session.commit()

            with patch("app.services.order.notify_oms") as svc_oms, \
                 patch("app.services.order.notify_vfs") as svc_vfs, \
                 patch("app.services.order.enqueue_status_change_email"), \
                 patch.object(
                     order_service, "return_qpmn_order",
                     return_value={"success": True, "status_code": 200, "data": {}},
                 ):
                svc_oms.delay = MagicMock()
                svc_vfs.delay = MagicMock()
                result = order_service.return_order(
                    session, order, return_payload={"reason": "damaged in transit"},
                )

            assert result.status == OrderStatus.RETURNING
            svc_oms.delay.assert_called_once()
            # VFS is never part of the return flow.
            svc_vfs.delay.assert_not_called()

            logs = session.exec(
                select(WebhookLog).where(
                    WebhookLog.direction == WebhookDirection.OUTBOUND,
                    WebhookLog.order_id == "ord-rn",
                )
            ).all()
            by_source = {log.source: log for log in logs}
            assert by_source["OMS"].event_status == "order_returning"
            assert by_source["OMS"].payload == {
                "orderNo": "ord-rn", "status": "returning", "shipments": [],
            }
            assert "VFS" not in by_source
