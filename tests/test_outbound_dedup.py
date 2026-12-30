"""Outbound dedup: each (order, channel, event) is delivered at most once.

Once an outbound WebhookLog row (OMS or VFS source) for the same order +
event_status is ``processed``, later identical rows are marked ``skipped``
by the notify tasks instead of re-sending — covers repeated QPMN events,
TI-65 per-component "order_item_produced" pushes after the first delivered
one, and manual re-triggers. Failed / still-retrying rows never block a
later attempt; the dedup key is scoped per channel.
"""
import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.models.order import Order, OrderStatus, OrderType
from app.models.webhook_log import (
    WebhookDirection,
    WebhookLog,
    WebhookProcessStatus,
)
from app.tasks import notifications as notifications_tasks
from app.tasks.notifications import notify_oms, notify_vfs

ORDER_ID = "ord-dedup"


@pytest.fixture(name="dedup_env")
def dedup_env_fixture(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(notifications_tasks, "engine", engine)
    calls = {"oms": 0, "vfs": 0}
    monkeypatch.setattr(
        notifications_tasks.oms_service, "update_order_status",
        lambda **kw: calls.__setitem__("oms", calls["oms"] + 1) or {
            "success": True, "status_code": 200, "response": {"success": True},
            "request_payload": {"orderNo": "x"},
        },
    )
    monkeypatch.setattr(
        notifications_tasks.vfs_service, "send_status_postback",
        lambda **kw: calls.__setitem__("vfs", calls["vfs"] + 1) or {
            "success": True, "status_code": 200, "response": {},
            "request_payload": {},
        },
    )
    with Session(engine) as session:
        session.add(Order(
            order_id=ORDER_ID, source_account="acct", source_order_id="DEDUP-1",
            status=OrderStatus.PRODUCED, store_id="store-1", type=OrderType.BASE_CARD,
        ))
        session.commit()
        yield session, calls
    SQLModel.metadata.drop_all(engine)


def _outbound_log(session, *, source, event_status, process_status, store_order_item_id=None):
    log = WebhookLog(
        direction=WebhookDirection.OUTBOUND,
        source=source,
        order_id=ORDER_ID,
        source_order_id="DEDUP-1",
        store_order_item_id=store_order_item_id,
        event_status=event_status,
        payload={},
        process_status=process_status,
    )
    session.add(log)
    session.commit()
    session.refresh(log)
    return log


class TestOMSDedup:
    def test_duplicate_event_skipped(self, dedup_env):
        session, calls = dedup_env
        _outbound_log(
            session, source="OMS", event_status="order_item_produced",
            process_status=WebhookProcessStatus.PROCESSED,
        )
        new_log = _outbound_log(
            session, source="OMS", event_status="order_item_produced",
            process_status=WebhookProcessStatus.RECEIVED,
        )

        assert notify_oms(new_log.id, ORDER_ID, "printed") is True
        assert calls["oms"] == 0
        session.refresh(new_log)
        assert new_log.process_status == WebhookProcessStatus.SKIPPED
        assert "Duplicate outbound event 'order_item_produced'" in new_log.details

    def test_first_delivery_goes_through(self, dedup_env):
        session, calls = dedup_env
        new_log = _outbound_log(
            session, source="OMS", event_status="package_shipped",
            process_status=WebhookProcessStatus.RECEIVED,
        )

        assert notify_oms(new_log.id, ORDER_ID, "shipped") is True
        assert calls["oms"] == 1
        session.refresh(new_log)
        assert new_log.process_status == WebhookProcessStatus.PROCESSED

    def test_failed_previous_row_does_not_block(self, dedup_env):
        session, calls = dedup_env
        _outbound_log(
            session, source="OMS", event_status="order_item_canceled",
            process_status=WebhookProcessStatus.FAILED,
        )
        new_log = _outbound_log(
            session, source="OMS", event_status="order_item_canceled",
            process_status=WebhookProcessStatus.RECEIVED,
        )

        assert notify_oms(new_log.id, ORDER_ID, "cancelled") is True
        assert calls["oms"] == 1

    def test_different_event_not_blocked(self, dedup_env):
        session, calls = dedup_env
        _outbound_log(
            session, source="OMS", event_status="order_item_produced",
            process_status=WebhookProcessStatus.PROCESSED,
        )
        new_log = _outbound_log(
            session, source="OMS", event_status="package_shipped",
            process_status=WebhookProcessStatus.RECEIVED,
        )

        assert notify_oms(new_log.id, ORDER_ID, "shipped") is True
        assert calls["oms"] == 1

    def test_per_item_events_dedup_by_item_id(self, dedup_env):
        """order_item_audited / order_item_produced fire once per QPMN line
        item — each item's event is delivered exactly once; only repeats of
        the SAME item are skipped."""
        session, calls = dedup_env
        for event_status in ("order_item_audited", "order_item_produced"):
            _outbound_log(
                session, source="OMS", event_status=event_status,
                process_status=WebhookProcessStatus.PROCESSED,
                store_order_item_id="item-A",
            )
            # Same item again → skipped.
            same_item = _outbound_log(
                session, source="OMS", event_status=event_status,
                process_status=WebhookProcessStatus.RECEIVED,
                store_order_item_id="item-A",
            )
            assert notify_oms(same_item.id, ORDER_ID, "printed") is True
            # A different item → delivered.
            other_item = _outbound_log(
                session, source="OMS", event_status=event_status,
                process_status=WebhookProcessStatus.RECEIVED,
                store_order_item_id="item-B",
            )
            assert notify_oms(other_item.id, ORDER_ID, "printed") is True

            session.refresh(same_item)
            session.refresh(other_item)
            assert same_item.process_status == WebhookProcessStatus.SKIPPED
            assert other_item.process_status == WebhookProcessStatus.PROCESSED

        # One delivered row per item (2 events x item-B) + the audited item-A
        # PROCESSED seed: item-A was only seeded, never re-delivered.
        assert calls["oms"] == 2


class TestVFSDedup:
    # The VFS channel only ever delivers 'shipped' (the notify_vfs task
    # guards every other status away), so the VFS dedup tests key on the
    # shipped event.

    def test_duplicate_event_skipped(self, dedup_env):
        session, calls = dedup_env
        _outbound_log(
            session, source="VFS", event_status="package_shipped",
            process_status=WebhookProcessStatus.PROCESSED,
        )
        new_log = _outbound_log(
            session, source="VFS", event_status="package_shipped",
            process_status=WebhookProcessStatus.RECEIVED,
        )

        assert notify_vfs(new_log.id, ORDER_ID, "shipped") is True
        assert calls["vfs"] == 0
        session.refresh(new_log)
        assert new_log.process_status == WebhookProcessStatus.SKIPPED

    def test_oms_processed_row_does_not_block_vfs(self, dedup_env):
        # The dedup key is scoped per channel: an OMS delivery never
        # suppresses the VFS one for the same event.
        session, calls = dedup_env
        _outbound_log(
            session, source="OMS", event_status="package_shipped",
            process_status=WebhookProcessStatus.PROCESSED,
        )
        new_log = _outbound_log(
            session, source="VFS", event_status="package_shipped",
            process_status=WebhookProcessStatus.RECEIVED,
        )

        assert notify_vfs(new_log.id, ORDER_ID, "shipped") is True
        assert calls["vfs"] == 1

    def test_non_shipped_status_skipped_before_dedup(self, dedup_env):
        # Business rule: the VFS postback only carries 'shipped'. Any other
        # status stops at the task guard (SKIPPED audit trail), never
        # reaching the dedup query or the transport.
        session, calls = dedup_env
        new_log = _outbound_log(
            session, source="VFS", event_status="order_item_produced",
            process_status=WebhookProcessStatus.RECEIVED,
        )

        assert notify_vfs(new_log.id, ORDER_ID, "printed") is True
        assert calls["vfs"] == 0
        session.refresh(new_log)
        assert new_log.process_status == WebhookProcessStatus.SKIPPED
        assert "only carries 'shipped'" in (new_log.details or "")
        assert "printed" in (new_log.details or "")

    def test_non_shipped_status_skipped_even_for_rework(self, dedup_env):
        # The shipped-only guard sits BEFORE the rework guard's sibling
        # position — either guard alone suppresses the send.
        session, calls = dedup_env
        new_log = _outbound_log(
            session, source="VFS", event_status="order_cancelled",
            process_status=WebhookProcessStatus.RECEIVED,
        )

        assert notify_vfs(new_log.id, ORDER_ID, "cancelled") is True
        assert calls["vfs"] == 0
        session.refresh(new_log)
        assert new_log.process_status == WebhookProcessStatus.SKIPPED
