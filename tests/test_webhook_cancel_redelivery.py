"""Cancelled->cancelled webhook echo must guarantee cancel notification
delivery to BOTH OMS and VFS — unless a channel was deliberately skipped
by the cancel-path flags.

Delivery is decided by each channel's outbound cancel logs, not by whether
the status transition applies: an already-cancelled order receiving
order_item_canceled (QPMN echoes the cancel per item after a VFS/OMS-
initiated cancel, or another item's event already moved the order)
re-delivers to any channel that still needs it — FAILED (retries
exhausted) or no log at all. A SKIPPED marker (written by cancel_order
when OMS_CANCEL_NOTIFY_VFS / CONTENT_CANCEL_NOTIFY gate a channel off)
blocks the back-fill: the flag decision survives the echo.
"""
import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.config import settings
from app.core.database import get_session
from app.main import app
from app.models.client import Client
from app.models.order import Order, OrderStatus
from app.models.webhook_log import WebhookLog, WebhookDirection, WebhookProcessStatus
from app.services.order import order_service

STORE_KEY = "test-store-key"
STORE_ORDER_ID = "527392662"
ITEM_ID = "527392663"


def _sign(body: bytes) -> str:
    return hmac.new(STORE_KEY.encode("utf-8"), body, hashlib.sha256).hexdigest()


@pytest.fixture(name="client_session")
def client_session_fixture():
    """TestClient wired to a fresh in-memory DB; Celery notify tasks stubbed."""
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
        order = Order(
            order_id="order-1", source_account="test", source_order_id="SRC-1",
            status=OrderStatus.CANCELLED, store_id="527017773",
            store_order_id=STORE_ORDER_ID, store_order_item_ids=[ITEM_ID],
        )
        session.add(order)
        session.commit()

        app.dependency_overrides[get_session] = lambda: session
        with patch("app.main.create_db_and_tables", lambda: None), \
             patch("app.api.webhooks.notify_oms") as mock_oms, \
             patch("app.api.webhooks.notify_vfs") as mock_vfs, \
             patch("app.tasks.notifications.notify_order_status_email") as mock_email, \
             TestClient(app) as client:
            mock_oms.delay = MagicMock()
            mock_vfs.delay = MagicMock()
            mock_email.delay = MagicMock()
            yield client, session, mock_oms, mock_vfs
        app.dependency_overrides.clear()


def _post_order_item_canceled(client: TestClient) -> "object":
    payload = {
        "id": ITEM_ID,
        "orderId": int(STORE_ORDER_ID),
        "status": "canceled",
        "shipments": [],
    }
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "x-qpmn-event-type": "order_item_canceled",
        "x-qpmn-event-id": "evt-cancel-1",
        "x-qpmn-hmac-sha256": _sign(body),
    }
    return client.post("/api/webhook/qpmn/order-status", content=body, headers=headers)


def _seed_cancel_log(session: Session, source: str, status: WebhookProcessStatus) -> None:
    session.add(WebhookLog(
        direction=WebhookDirection.OUTBOUND,
        source=source,
        order_id="order-1",
        source_order_id="SRC-1",
        store_order_id=STORE_ORDER_ID,
        event_status="order_cancelled",
        payload={},
        process_status=status,
    ))
    session.commit()


def _outbound_cancel_logs(session: Session, source: str) -> list:
    return session.exec(
        select(WebhookLog).where(
            WebhookLog.direction == WebhookDirection.OUTBOUND,
            WebhookLog.source == source,
            WebhookLog.order_id == "order-1",
        )
    ).all()


class TestCancelEchoRedelivery:
    def test_never_notified_redelivers_to_both(self, client_session):
        # No outbound cancel logs at all (e.g. cancel happened on a path
        # that skipped notifications, or QPMN cancelled spontaneously while
        # the order was already cancelled) -> both channels get the event.
        client, session, mock_oms, mock_vfs = client_session

        resp = _post_order_item_canceled(client)

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert "re-delivered" in body["message"]
        assert "OMS" in body["message"] and "VFS" in body["message"]

        mock_oms.delay.assert_called_once()
        mock_vfs.delay.assert_called_once()

        oms_logs = _outbound_cancel_logs(session, "OMS")
        vfs_logs = _outbound_cancel_logs(session, "VFS")
        assert len(oms_logs) == 1
        assert len(vfs_logs) == 1
        assert oms_logs[0].event_status == "order_cancelled"
        assert oms_logs[0].payload["status"] == "cancelled"
        assert vfs_logs[0].payload["sourceOrderId"] == "SRC-1"
        assert vfs_logs[0].payload["status"] == "cancelled"

        # The inbound log reflects meaningful processing (not a skip).
        inbound = session.exec(
            select(WebhookLog).where(
                WebhookLog.direction == WebhookDirection.INBOUND,
                WebhookLog.source == "QPMN",
            )
        ).all()
        assert inbound[-1].process_status == WebhookProcessStatus.PROCESSED

    def test_already_notified_skips_redelivery(self, client_session):
        # Cancel-path notifications already delivered on both channels ->
        # the echo is a pure duplicate: no new outbound logs or tasks.
        client, session, mock_oms, mock_vfs = client_session
        _seed_cancel_log(session, "OMS", WebhookProcessStatus.PROCESSED)
        _seed_cancel_log(session, "VFS", WebhookProcessStatus.PROCESSED)

        resp = _post_order_item_canceled(client)

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert "already sent" in body["message"]

        mock_oms.delay.assert_not_called()
        mock_vfs.delay.assert_not_called()
        assert len(_outbound_cancel_logs(session, "OMS")) == 1  # only the seed
        assert len(_outbound_cancel_logs(session, "VFS")) == 1  # only the seed

    def test_inflight_notification_counts_as_sent(self, client_session):
        # A RECEIVED log means the notify task is queued or retrying —
        # re-delivering now would duplicate once the in-flight one lands.
        client, session, mock_oms, mock_vfs = client_session
        _seed_cancel_log(session, "OMS", WebhookProcessStatus.RECEIVED)
        _seed_cancel_log(session, "VFS", WebhookProcessStatus.RECEIVED)

        resp = _post_order_item_canceled(client)

        assert resp.status_code == 200
        assert "already sent" in resp.json()["message"]
        mock_oms.delay.assert_not_called()
        mock_vfs.delay.assert_not_called()

    def test_failed_channel_gets_fresh_delivery(self, client_session):
        # OMS was notified, VFS retries were exhausted (FAILED) -> only
        # VFS gets a fresh notification.
        client, session, mock_oms, mock_vfs = client_session
        _seed_cancel_log(session, "OMS", WebhookProcessStatus.PROCESSED)
        _seed_cancel_log(session, "VFS", WebhookProcessStatus.FAILED)

        resp = _post_order_item_canceled(client)

        assert resp.status_code == 200
        body = resp.json()
        assert "re-delivered" in body["message"]
        assert "VFS" in body["message"] and "OMS" not in body["message"]

        mock_oms.delay.assert_not_called()
        mock_vfs.delay.assert_called_once()
        assert len(_outbound_cancel_logs(session, "OMS")) == 1  # only the seed
        assert len(_outbound_cancel_logs(session, "VFS")) == 2  # seed + fresh

    def test_skipped_marker_blocks_backfill(self, client_session):
        # The cancel path gated both channels off (SKIPPED markers, e.g.
        # internal cancel with CONTENT_CANCEL_NOTIFY=false) -> the echo
        # must respect the flags and deliver nothing.
        client, session, mock_oms, mock_vfs = client_session
        _seed_cancel_log(session, "OMS", WebhookProcessStatus.SKIPPED)
        _seed_cancel_log(session, "VFS", WebhookProcessStatus.SKIPPED)

        resp = _post_order_item_canceled(client)

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert "already sent" in body["message"]

        mock_oms.delay.assert_not_called()
        mock_vfs.delay.assert_not_called()
        assert len(_outbound_cancel_logs(session, "OMS")) == 1  # only the seed
        assert len(_outbound_cancel_logs(session, "VFS")) == 1  # only the seed

    def test_failed_beats_skipped_marker(self, client_session):
        # A SKIPPED marker followed by an actual FAILED attempt (an earlier
        # echo re-delivery that exhausted its retries) -> the channel is
        # retry-worthy again.
        client, session, mock_oms, mock_vfs = client_session
        _seed_cancel_log(session, "VFS", WebhookProcessStatus.SKIPPED)
        _seed_cancel_log(session, "VFS", WebhookProcessStatus.FAILED)

        resp = _post_order_item_canceled(client)

        assert resp.status_code == 200
        body = resp.json()
        assert "VFS" in body["message"]
        mock_oms.delay.assert_called_once()
        mock_vfs.delay.assert_called_once()


class TestCancelPathSkipMarkers:
    """cancel_order writes SKIPPED marker logs for flag-gated channels."""

    def _cancel_with_flags(self, initiated_by: str, oms_flag: bool, content_flag: bool):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(engine)
        with Session(engine) as session:
            order = Order(
                order_id="order-2", source_account="test",
                source_order_id="SRC-2", status=OrderStatus.PENDING,
                store_id="527017773", store_order_id=STORE_ORDER_ID,
            )
            session.add(order)
            session.commit()

            with patch.object(settings, "OMS_CANCEL_NOTIFY_VFS", oms_flag), \
                 patch.object(settings, "CONTENT_CANCEL_NOTIFY", content_flag), \
                 patch("app.services.order.notify_oms") as svc_oms, \
                 patch("app.services.order.notify_vfs") as svc_vfs, \
                 patch("app.services.order.enqueue_status_change_email"), \
                 patch.object(
                     order_service, "cancel_qpmn_order",
                     return_value={"success": True, "status_code": 200, "data": {}},
                 ):
                svc_oms.delay = MagicMock()
                svc_vfs.delay = MagicMock()
                order_service.cancel_order(
                    session, order, initiated_by=initiated_by,
                )
            session.expire_all()
            order = session.exec(select(Order).where(Order.order_id == "order-2")).one()
            logs = session.exec(
                select(WebhookLog).where(
                    WebhookLog.direction == WebhookDirection.OUTBOUND,
                    WebhookLog.order_id == "order-2",
                )
            ).all()
            return order, logs, svc_oms, svc_vfs

    def test_oms_initiated_flag_off_marks_vfs_skipped(self):
        # OMS_CANCEL_NOTIFY_VFS=false: OMS gets a RECEIVED dispatch log, VFS
        # gets a SKIPPED marker the webhook echo will respect.
        order, logs, svc_oms, svc_vfs = self._cancel_with_flags(
            initiated_by="oms", oms_flag=False, content_flag=True,
        )
        assert order.status == OrderStatus.CANCELLED
        by_source = {log.source: log for log in logs}
        assert by_source["OMS"].process_status == WebhookProcessStatus.RECEIVED
        assert by_source["VFS"].process_status == WebhookProcessStatus.SKIPPED
        assert "skipped by policy" in (by_source["VFS"].details or "").lower()
        svc_oms.delay.assert_called_once()
        svc_vfs.delay.assert_not_called()

    def test_internal_flag_off_marks_both_skipped(self):
        # CONTENT_CANCEL_NOTIFY=false: both channels get SKIPPED markers
        # and no notify task is dispatched.
        order, logs, svc_oms, svc_vfs = self._cancel_with_flags(
            initiated_by=None, oms_flag=False, content_flag=False,
        )
        assert order.status == OrderStatus.CANCELLED
        by_source = {log.source: log for log in logs}
        assert by_source["OMS"].process_status == WebhookProcessStatus.SKIPPED
        assert by_source["VFS"].process_status == WebhookProcessStatus.SKIPPED
        svc_oms.delay.assert_not_called()
        svc_vfs.delay.assert_not_called()
