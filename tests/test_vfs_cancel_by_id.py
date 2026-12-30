"""PUT /api/order/{order_id}/cancel — VFS cancel by internal order id.

Rules under test:
* success responds with the SiteFlow-style cancel body (destination +
  orderData objects): destination.id = the internal order_id (the
  creation response's ``_id``), orderData.sourceOrderId echoes VFS's
  ORIGINAL submitted id (with its ``_S<shipment>`` tail), status
  "cancelled";
* a non-cancellable status (shipped / already cancelled) returns the
  ofError envelope with code 215 "Order already cancelled or shipped";
* unknown id / cross-store -> 404 (ofError envelope);
* QPMN cancel failure -> 502;
* the cancellation goes through OrderService.cancel_order with
  initiated_by="vfs" (VFS-only notifications) and a confirmed base-card
  cancel cascades to the base's active parallel cards.
"""
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.auth_oneflow import verify_oneflow_auth, get_client_store_id
from app.core.database import get_session
from app.main import app
from app.models.order import Order, OrderStatus, OrderType
from app.services.order import order_service

STORE_ID = "store-1"


@pytest.fixture(name="client_session")
def client_session_fixture(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    # create_order dispatches the RECEIVED email — no Celery worker in CI.
    monkeypatch.setattr(
        "app.tasks.notifications.notify_order_status_email.delay",
        lambda **kw: None,
    )
    with Session(engine) as session:
        app.dependency_overrides[get_session] = lambda: session
        app.dependency_overrides[verify_oneflow_auth] = lambda: None
        app.dependency_overrides[get_client_store_id] = lambda: STORE_ID
        with patch("app.main.create_db_and_tables", lambda: None), TestClient(app) as client:
            yield client, session
        app.dependency_overrides.clear()


CANCEL_URL = "/api/order/{order_id}/cancel"


def _add_order(
    session,
    *,
    order_id="1def8250-1828-4d53-a5be-ac92926d7e9e",
    source_order_id="UK-1273003-S",
    submitted_source_order_id="UK-1273003-S_S1222704",
    status=OrderStatus.PROCESSING,
    order_type=OrderType.BASE_CARD,
    store_id=STORE_ID,
    store_order_id=None,
):
    order = Order(
        order_id=order_id,
        source_account="qp",
        source_order_id=source_order_id,
        destination={"name": "qp"},
        order_data={"sourceOrderId": submitted_source_order_id, "items": []},
        status=status,
        store_id=store_id,
        type=order_type,
        store_order_id=store_order_id,
    )
    session.add(order)
    session.commit()
    return order


class TestCancelOrderById:
    def test_success_returns_siteflow_cancel_body(self, client_session):
        client, session = client_session
        order = _add_order(session)

        with patch.object(order_service, "cancel_qpmn_order",
                          return_value={"success": True}) as qpmn_mock, \
             patch("app.services.order.notify_oms") as mock_oms, \
             patch("app.services.order.notify_vfs") as mock_vfs, \
             patch("app.services.order.enqueue_status_change_email"):
            mock_oms.delay = MagicMock()
            mock_vfs.delay = MagicMock()
            resp = client.put(CANCEL_URL.format(order_id=order.order_id))

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body == {
            "destination": {"name": "qp", "id": "1def8250-1828-4d53-a5be-ac92926d7e9e"},
            "orderData": {"sourceOrderId": "UK-1273003-S_S1222704", "status": "cancelled"},
        }
        qpmn_mock.assert_called_once()
        session.refresh(order)
        assert order.status == OrderStatus.CANCELLED
        # VFS-initiated cancellation: VFS notified, OMS never
        assert mock_vfs.delay.called
        assert not mock_oms.delay.called
        # timeline entry marks the initiator
        assert any(e.get("action") == "vfs_cancel_requested" for e in order.logs)

    def test_shipped_order_returns_code_215(self, client_session):
        client, session = client_session
        order = _add_order(session, status=OrderStatus.SHIPPED)

        resp = client.put(CANCEL_URL.format(order_id=order.order_id))

        assert resp.status_code == 400
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["ofError"] is True
        assert body["error"]["statusCode"] == 400
        assert body["error"]["code"] == 215
        assert body["error"]["message"] == "Order already cancelled or shipped"
        session.refresh(order)
        assert order.status == OrderStatus.SHIPPED  # unchanged

    def test_already_cancelled_returns_code_215(self, client_session):
        client, session = client_session
        order = _add_order(session, status=OrderStatus.CANCELLED)

        resp = client.put(CANCEL_URL.format(order_id=order.order_id))

        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == 215

    def test_unknown_order_returns_404(self, client_session):
        client, _ = client_session

        resp = client.put(CANCEL_URL.format(order_id="nope-nope"))

        assert resp.status_code == 404
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["ofError"] is True
        assert body["error"]["code"] == 404
        assert "not found" in body["error"]["message"]

    def test_cross_store_order_returns_404(self, client_session):
        client, session = client_session
        # belongs to another store — invisible to this client's scope
        order = _add_order(session, store_id="store-2")

        resp = client.put(CANCEL_URL.format(order_id=order.order_id))

        assert resp.status_code == 404

    def test_qpmn_failure_returns_502(self, client_session):
        client, session = client_session
        order = _add_order(session)

        from app.services.order import QPMNCancelError
        with patch.object(
            order_service, "cancel_qpmn_order",
            return_value={"success": False, "error": "boom", "status_code": 500},
        ):
            resp = client.put(CANCEL_URL.format(order_id=order.order_id))

        assert resp.status_code == 502
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == 502
        session.refresh(order)
        assert order.status == OrderStatus.PROCESSING  # unchanged

    def test_base_card_cancel_cascades_to_parallel_cards(self, client_session):
        client, session = client_session
        base = _add_order(session)
        parallel = _add_order(
            session,
            order_id="pc-1",
            source_order_id="UK-1273003-S-1_S1222704",
            submitted_source_order_id="UK-1273003-S_S1222704",
            order_type=OrderType.PARALLEL_CARD,
            store_order_id="qpmn-pc-1",
        )

        with patch.object(order_service, "cancel_qpmn_order",
                          return_value={"success": True}), \
             patch("app.services.order.notify_oms") as mock_oms, \
             patch("app.services.order.notify_vfs") as mock_vfs, \
             patch("app.services.order.enqueue_status_change_email"), \
             patch("app.services.order.enqueue_return_rework_category_email"):
            mock_oms.delay = MagicMock()
            mock_vfs.delay = MagicMock()
            resp = client.put(CANCEL_URL.format(order_id=base.order_id))

        assert resp.status_code == 200, resp.text
        session.refresh(parallel)
        assert parallel.status == OrderStatus.CANCELLED
