"""A parallel-card order is still created and pushed to QPMN even when its
base card is already cancelled (find_parallel_card_parent matches by
source_order_id only, ignoring the base's status) — cancelling it too early
would mean QPMN never sees the item. Instead, once QPMN confirms receipt
(``order_item_received``) for a parallel card whose base card is already
cancelled, the parallel card is auto-cancelled at that point (see
app/api/webhooks.py).
"""
import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.database import get_session
from app.main import app
from app.models.client import Client
from app.models.order import Order, OrderStatus, OrderType
from app.models.webhook_log import WebhookLog, WebhookDirection, WebhookProcessStatus
from app.services.order import order_service

STORE_KEY = "test-store-key"
BASE_SOURCE_ORDER_ID = "TI-97-006"
PARALLEL_SOURCE_ORDER_ID = "TI-97-006-1_S124"
PARALLEL_STORE_ORDER_ID = "25900"
ITEM_ID = "item-124"


def _sign(body: bytes) -> str:
    return hmac.new(STORE_KEY.encode("utf-8"), body, hashlib.sha256).hexdigest()


@pytest.fixture(name="client_session")
def client_session_fixture():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Client(
            name="test-client", store_id="527017773", store_key=STORE_KEY,
            token="test-token", secret="test-secret",
        ))
        base_card = Order(
            order_id="order-base", source_account="test", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.CANCELLED, store_id="527017773", store_order_id="25899",
            type=OrderType.BASE_CARD,
        )
        parallel_card = Order(
            order_id="order-parallel", source_account="test", source_order_id=PARALLEL_SOURCE_ORDER_ID,
            status=OrderStatus.PROCESSING, store_id="527017773", store_order_id=PARALLEL_STORE_ORDER_ID,
            type=OrderType.PARALLEL_CARD, store_order_item_ids=[ITEM_ID],
        )
        session.add(base_card)
        session.add(parallel_card)
        session.commit()

        app.dependency_overrides[get_session] = lambda: session
        with patch("app.main.create_db_and_tables", lambda: None), \
             patch.object(order_service, "query_qpmn_order", return_value={"success": False}), \
             patch("app.api.webhooks.notify_oms") as mock_oms, \
             patch("app.api.webhooks.notify_vfs") as mock_vfs, \
             patch("app.services.order.notify_oms") as mock_oms_internal, \
             patch("app.services.order.notify_vfs") as mock_vfs_internal, \
             patch("app.tasks.notifications.notify_order_status_email") as mock_email, \
             TestClient(app) as client:
            mock_oms.delay = MagicMock()
            mock_vfs.delay = MagicMock()
            mock_oms_internal.delay = MagicMock()
            mock_vfs_internal.delay = MagicMock()
            mock_email.delay = MagicMock()
            yield client, session, mock_oms, mock_vfs
        app.dependency_overrides.clear()


def _post_order_item_received(client: TestClient, store_order_id: str, event_id: str = "evt-recv-1") -> "object":
    payload = {"id": ITEM_ID, "orderId": int(store_order_id), "status": "order_item_received"}
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "x-qpmn-event-type": "order_item_received",
        "x-qpmn-event-id": event_id,
        "x-qpmn-hmac-sha256": _sign(body),
    }
    return client.post("/api/webhook/qpmn/order-status", content=body, headers=headers)


class TestParallelCardAutoCancel:
    def test_parallel_card_auto_cancelled_when_base_already_cancelled(self, client_session):
        client, session, mock_oms, mock_vfs = client_session

        with patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}) as mock_cancel_api:
            resp = _post_order_item_received(client, PARALLEL_STORE_ORDER_ID)

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert "auto-cancelled" in body["message"]
        mock_cancel_api.assert_called_once()

        session.expire_all()
        order = session.exec(select(Order).where(Order.order_id == "order-parallel")).first()
        assert order.status == OrderStatus.CANCELLED

        inbound = session.exec(
            select(WebhookLog).where(
                WebhookLog.event_id == "evt-recv-1",
                WebhookLog.direction == WebhookDirection.INBOUND,
            )
        ).first()
        assert inbound.process_status == WebhookProcessStatus.PROCESSED

    def test_parallel_card_not_cancelled_when_base_still_active(self, client_session):
        client, session, mock_oms, mock_vfs = client_session
        base_card = session.exec(select(Order).where(Order.order_id == "order-base")).first()
        base_card.status = OrderStatus.PROCESSING
        session.add(base_card)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_order") as mock_cancel_api:
            resp = _post_order_item_received(client, PARALLEL_STORE_ORDER_ID, event_id="evt-recv-2")

        assert resp.status_code == 200
        mock_cancel_api.assert_not_called()

        session.expire_all()
        order = session.exec(select(Order).where(Order.order_id == "order-parallel")).first()
        assert order.status == OrderStatus.PROCESSING

    def test_base_card_itself_is_not_auto_cancelled(self, client_session):
        """order.type == BASE_CARD never matches the auto-cancel branch, even
        if (hypothetically) it somehow resolved a parallel-card parent of
        its own — this just confirms the type gate holds."""
        client, session, mock_oms, mock_vfs = client_session
        base_card = session.exec(select(Order).where(Order.order_id == "order-base")).first()
        base_card.status = OrderStatus.PROCESSING
        session.add(base_card)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_order") as mock_cancel_api:
            payload = {"id": "item-base", "orderId": 25899, "status": "order_item_received"}
            body = json.dumps(payload).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "x-qpmn-event-type": "order_item_received",
                "x-qpmn-event-id": "evt-recv-3",
                "x-qpmn-hmac-sha256": _sign(body),
            }
            resp = client.post("/api/webhook/qpmn/order-status", content=body, headers=headers)

        assert resp.status_code == 200
        mock_cancel_api.assert_not_called()

        session.expire_all()
        order = session.exec(select(Order).where(Order.order_id == "order-base")).first()
        assert order.status == OrderStatus.PROCESSING

    def test_auto_cancel_failure_falls_through_to_normal_handling(self, client_session):
        """If QPMN's cancel API call fails, the webhook still acks normally
        (falls through to the usual order_item_received handling) instead of
        erroring out — the next order_item_received retry (or a future
        event) gets another chance."""
        client, session, mock_oms, mock_vfs = client_session

        with patch.object(
            order_service, "cancel_qpmn_order",
            side_effect=RuntimeError("QPMN unreachable"),
        ):
            resp = _post_order_item_received(client, PARALLEL_STORE_ORDER_ID, event_id="evt-recv-4")

        assert resp.status_code == 200
        assert resp.json()["success"] is True

        session.expire_all()
        order = session.exec(select(Order).where(Order.order_id == "order-parallel")).first()
        assert order.status != OrderStatus.CANCELLED
