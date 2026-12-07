"""Unit tests for the platform reorder flow.

Covers the four legs of the feature:
1. Sequence derivation — RE-{n} numbering per parent root, numbers never
   reused (cancelled and soft-deleted chain rows included), reorder and
   parallel-card parents rejected.
2. order_service.create_reorder_order — full and partial item selection,
   design-file reuse with key remapping, address copy/override, order_data
   reorder metadata, and the validation errors (quantity, selectors,
   missing files / address, duplicate id).
3. Notification guard — notify_oms/notify_vfs mark their outbound
   WebhookLog SKIPPED for REWORK orders without ever calling the
   OMS/VFS transports (the single funnel every dispatch goes through).
4. Platform endpoint POST /api/platform/orders/{order_id}/reorder —
   happy paths and error codes (404/409/400/422) with store scoping.
"""
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.auth_jwt import require_editor_or_above
from app.core.database import get_session
from app.main import app
from app.models.address import Address, AddressType
from app.models.order import Order, OrderStatus, OrderType
from app.models.product import Sku
from app.models.user import UserRole
from app.models.webhook_log import (
    WebhookLog,
    WebhookDirection,
    WebhookProcessStatus,
)
from app.services.order import (
    order_service,
    ReorderValidationError,
    ReorderConflictError,
)
from app.tasks import notifications as notifications_tasks
from app.tasks.orders import publish_order
from app.tasks.notifications import notify_oms, notify_vfs


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture(name="svc_env")
def svc_env_fixture(monkeypatch):
    """In-memory engine + session with the Celery dispatches stubbed."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    from app.tasks.notifications import notify_order_status_email
    monkeypatch.setattr(publish_order, "apply_async", lambda *a, **kw: None)
    monkeypatch.setattr(notify_order_status_email, "delay", lambda **kw: None)
    with Session(engine) as session:
        _add_skus(session)
        yield session
    SQLModel.metadata.drop_all(engine)


def _add_skus(session) -> None:
    for sku_id in ("SKU-A", "SKU-B"):
        session.add(Sku(
            sku_id=sku_id,
            code=f"code-{sku_id}",
            product_id=f"prod-{sku_id}",
            store_id="store-1",
            source_sku=sku_id,
        ))
    session.commit()


def _default_items():
    return [
        {
            "sku": "SKU-A",
            "sourceItemId": "A1",
            "quantity": 5,
            "components": [{"path": "https://oss/expired-a"}],
        },
        {
            "sku": "SKU-B",
            "sourceItemId": "B1",
            "quantity": 3,
            "components": [{"path": "https://oss/expired-b"}],
        },
    ]


def _make_parent(
    session,
    *,
    source_order_id="ROOT-1",
    order_id=None,
    status=OrderStatus.PRODUCED,
    order_type=OrderType.BASE_CARD,
    items=None,
    files=None,
    store_id="store-1",
    with_addresses=True,
    order_data_extra=None,
    is_active=True,
):
    order_data = {
        "sourceOrderId": source_order_id,
        "postbackAddress": "https://vfs/postback",
        "items": items if items is not None else _default_items(),
        "shipments": [{"shipTo": {"name": "John", "town": "NYC"}, "carrier": {"code": "fedex"}}],
    }
    if order_data_extra:
        order_data.update(order_data_extra)
    order = Order(
        order_id=order_id or str(uuid.uuid4()),
        source_account="vfs-account",
        source_order_id=source_order_id,
        destination={"name": "acct"},
        order_data=order_data,
        status=status,
        store_id=store_id,
        type=order_type,
        files=files if files is not None else {
            "A1": [{"url": "https://qpmn/file-a"}],
            "B1": [{"url": "https://qpmn/file-b"}],
        },
        store_order_id="qpmn-parent",
        is_active=is_active,
    )
    session.add(order)
    if with_addresses:
        for addr_type in (AddressType.DELIVERY, AddressType.BILLING):
            session.add(Address(
                order_id=order.order_id,
                type=addr_type,
                country="US",
                state="NY",
                city="NYC",
                address1="1 Main St",
                postcode="10001",
                first_name="John",
            ))
    session.commit()
    session.refresh(order)
    return order


def _reorder(session, parent, **kwargs):
    return order_service.create_reorder_order(
        session, parent=parent, created_by="tester", **kwargs
    )


# ---------------------------------------------------------------------------
# Sequence derivation
# ---------------------------------------------------------------------------

class TestReorderSequence:
    def test_first_reorder_is_re_1(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-001")
        order = _reorder(session, parent)
        assert order.source_order_id == "RE-1-UAT-001"

    def test_cancelled_chain_number_is_never_reused(self, svc_env):
        session = svc_env
        _make_parent(session, source_order_id="UAT-001")
        session.add(Order(
            order_id=str(uuid.uuid4()),
            source_account="vfs-account",
            source_order_id="RE-1-UAT-001",
            order_data={"items": []},
            status=OrderStatus.CANCELLED,
            store_id="store-1",
            type=OrderType.REWORK,
            is_active=True,
        ))
        session.commit()
        order = _reorder(session, session.exec(select(Order).where(
            Order.source_order_id == "UAT-001"
        )).one())
        assert order.source_order_id == "RE-2-UAT-001"

    def test_soft_deleted_chain_row_still_counts(self, svc_env):
        session = svc_env
        _make_parent(session, source_order_id="UAT-002")
        session.add(Order(
            order_id=str(uuid.uuid4()),
            source_account="vfs-account",
            source_order_id="RE-1-UAT-002",
            order_data={"items": []},
            status=OrderStatus.RECEIVED,
            store_id="store-1",
            type=OrderType.REWORK,
            is_active=False,  # soft-deleted via the platform delete API
        ))
        session.commit()
        order = _reorder(session, session.exec(select(Order).where(
            Order.source_order_id == "UAT-002"
        )).one())
        assert order.source_order_id == "RE-2-UAT-002"

    def test_other_roots_and_stores_do_not_interfere(self, svc_env):
        session = svc_env
        _make_parent(session, source_order_id="UAT-003")
        _make_parent(session, source_order_id="OTHER-1")
        session.add(Order(
            order_id=str(uuid.uuid4()),
            source_account="vfs-account",
            source_order_id="RE-9-OTHER-1",
            order_data={"items": []},
            status=OrderStatus.RECEIVED,
            store_id="store-1",
            type=OrderType.REWORK,
            is_active=True,
        ))
        session.commit()
        order = _reorder(session, session.exec(select(Order).where(
            Order.source_order_id == "UAT-003"
        )).one())
        assert order.source_order_id == "RE-1-UAT-003"

    def test_second_reorder_of_same_parent_increments_sequence(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-004")
        first = _reorder(session, parent)
        assert first.source_order_id == "RE-1-UAT-004"
        # A second reorder of the same parent (the reorder itself cannot be
        # reordered) takes the next sequence number on the same root.
        first.status = OrderStatus.CANCELLED
        session.add(first)
        session.commit()
        second = _reorder(session, parent)
        assert second.source_order_id == "RE-2-UAT-004"
        assert second.order_data["rework"]["root"] == "UAT-004"
        assert second.order_data["rework"]["parent_source_order_id"] == "UAT-004"

    def test_reorder_parent_cannot_be_reordered(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-005")
        rework = _reorder(session, parent)
        with pytest.raises(ReorderValidationError, match="cannot be reworked"):
            _reorder(session, rework)

    def test_parallel_parent_refs_rework_metadata(self, svc_env):
        from app.api.orders import _parallel_parent_refs
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-120")
        rework = _reorder(session, parent)
        assert _parallel_parent_refs(session, rework) == (
            parent.order_id, "UAT-120", "qpmn-parent",
        )

    def test_parallel_parent_refs_legacy_reorder_key_fallback(self, svc_env):
        # Rows created before the type-value rename carry their metadata
        # under the old "reorder" key — the refs must still resolve.
        from app.api.orders import _parallel_parent_refs
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-121")
        legacy = _make_parent(
            session,
            source_order_id="RE-1-UAT-121",
            order_type=OrderType.REWORK,
            order_data_extra={"reorder": {
                "parent_order_id": parent.order_id,
                "parent_source_order_id": "UAT-121",
                "parent_store_order_id": "qpmn-parent",
            }},
        )
        assert _parallel_parent_refs(session, legacy) == (
            parent.order_id, "UAT-121", "qpmn-parent",
        )


# ---------------------------------------------------------------------------
# create_reorder_order
# ---------------------------------------------------------------------------

class TestCreateReorderFull:
    def test_full_reorder_copies_everything(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-100")
        order = _reorder(session, parent)

        assert order.type == OrderType.REWORK
        assert order.status == OrderStatus.RECEIVED
        assert order.version == 1
        assert order.store_id == parent.store_id
        assert order.source_account == parent.source_account

        items = order.order_data["items"]
        assert [i["sourceItemId"] for i in items] == ["A1", "B1"]
        assert [i["quantity"] for i in items] == [5, 3]
        # postbackAddress is dropped — reorder status changes never go to VFS.
        assert order.order_data["postbackAddress"] is None
        assert order.order_data["sourceOrderId"] == "RE-1-UAT-100"

        meta = order.order_data["rework"]
        assert meta == {
            "root": "UAT-100",
            "sequence": 1,
            "parent_order_id": parent.order_id,
            "parent_source_order_id": "UAT-100",
            "parent_store_order_id": "qpmn-parent",
            "full": True,
            "created_by": "tester",
        }

        # Files: QPMN library entries reused verbatim.
        assert order.files["A1"] == [{"url": "https://qpmn/file-a"}]
        assert order.files["B1"] == [{"url": "https://qpmn/file-b"}]
        # The parent's own data is untouched.
        session.refresh(parent)
        assert parent.files["A1"] == [{"url": "https://qpmn/file-a"}]
        assert parent.status == OrderStatus.PRODUCED
        assert parent.source_order_id == "UAT-100"

        # Address rows copied and keyed to the new order.
        rows = session.exec(select(Address).where(
            Address.order_id == order.order_id
        )).all()
        assert sorted(r.type.value for r in rows) == ["billing", "delivery"]
        delivery = next(r for r in rows if r.type == AddressType.DELIVERY)
        assert delivery.city == "NYC" and delivery.first_name == "John"

        # Log records the provenance.
        rework_entries = [e for e in (order.logs or [])
                          if e.get("action") == "order_rework_created"]
        assert rework_entries and rework_entries[0]["worker"] == "platform_api"

    def test_partial_reorder_by_source_item_id(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-101")
        order = _reorder(session, parent, selectors=[
            {"sourceItemId": "B1", "quantity": 2},
        ])
        items = order.order_data["items"]
        assert len(items) == 1
        assert items[0]["sourceItemId"] == "B1"
        assert items[0]["quantity"] == 2
        assert order.order_data["rework"]["full"] is False
        # Single selected item keeps its (sourceItemId) key.
        assert order.files["B1"] == [{"url": "https://qpmn/file-b"}]

    def test_partial_reorder_remaps_index_composite_file_keys(self, svc_env):
        session = svc_env
        # Legacy items without sourceItemId: parent files live under
        # "{sku_id}-{parent index}" and must be re-keyed to the new index.
        items = [
            {"sku": "SKU-A", "quantity": 5},
            {"sku": "SKU-B", "quantity": 3},
        ]
        parent = _make_parent(
            session,
            source_order_id="UAT-102",
            items=items,
            files={"SKU-A-0": [{"url": "https://qpmn/file-a"}],
                   "SKU-B-1": [{"url": "https://qpmn/file-b"}]},
        )
        order = _reorder(session, parent, selectors=[
            {"itemIndex": 1, "quantity": 1},
        ])
        assert order.order_data["items"][0]["sku"] == "SKU-B"
        # Selected parent index 1 -> new index 0: the reader-side lookup key.
        assert order.files == {"SKU-B-0": [{"url": "https://qpmn/file-b"}]}

    def test_partial_reorder_preserves_parent_ordering(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-103")
        order = _reorder(session, parent, selectors=[
            {"sourceItemId": "B1", "quantity": 1},
            {"sourceItemId": "A1", "quantity": 2},
        ])
        assert [i["sourceItemId"] for i in order.order_data["items"]] == ["A1", "B1"]

    def test_ship_to_override_replaces_delivery_and_keeps_billing(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-104")
        ship_to = {
            "name": "Jane Roe", "address1": "9 Oak Ave", "town": "Boston",
            "state": "MA", "postcode": "02101", "isoCountry": "US",
            "phone": "+1-555-0100",
        }
        order = _reorder(session, parent, ship_to=ship_to)
        rows = session.exec(select(Address).where(
            Address.order_id == order.order_id
        )).all()
        delivery = next(r for r in rows if r.type == AddressType.DELIVERY)
        billing = next(r for r in rows if r.type == AddressType.BILLING)
        assert delivery.first_name == "Jane Roe"
        assert delivery.city == "Boston"
        assert delivery.address1 == "9 Oak Ave"
        assert delivery.country == "US"
        assert billing.city == "NYC"  # copied from the parent
        # order_data.shipments stays consistent with the override.
        assert order.order_data["shipments"][0]["shipTo"]["town"] == "Boston"


class TestCreateReorderValidation:
    def test_quantity_exceeding_parent_rejected(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-200")
        with pytest.raises(ReorderValidationError, match="between 1 and"):
            _reorder(session, parent, selectors=[{"sourceItemId": "A1", "quantity": 6}])

    def test_unknown_source_item_id_rejected(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-201")
        with pytest.raises(ReorderValidationError, match="No parent item"):
            _reorder(session, parent, selectors=[{"sourceItemId": "ZZ", "quantity": 1}])

    def test_item_index_out_of_range_rejected(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-202")
        with pytest.raises(ReorderValidationError, match="out of range"):
            _reorder(session, parent, selectors=[{"itemIndex": 5, "quantity": 1}])

    def test_duplicate_selection_rejected(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-203")
        with pytest.raises(ReorderValidationError, match="more than once"):
            _reorder(session, parent, selectors=[
                {"sourceItemId": "A1", "quantity": 1},
                {"itemIndex": 0, "quantity": 1},
            ])

    def test_both_identifiers_rejected(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-204")
        with pytest.raises(ReorderValidationError, match="Exactly one"):
            _reorder(session, parent, selectors=[
                {"sourceItemId": "A1", "itemIndex": 0, "quantity": 1},
            ])

    def test_missing_design_files_rejected(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-205", files={})
        with pytest.raises(ReorderValidationError, match="no uploaded design files"):
            _reorder(session, parent)

    def test_missing_delivery_address_rejected(self, svc_env):
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-206", with_addresses=False)
        with pytest.raises(ReorderValidationError, match="no stored delivery address"):
            _reorder(session, parent)

    def test_duplicate_active_id_conflict(self, svc_env, monkeypatch):
        # The duplicate guard only trips on a true race: max+1 numbering
        # means any pre-existing chain row just bumps the sequence, so a
        # collision requires an order inserted AFTER the sequence was
        # computed (e.g. a VFS submission carrying the exact RE-{n}-{root}
        # id landing between the computation and this check — the root-row
        # FOR UPDATE lock does not serialize those). Simulate that window
        # by making check_duplicate find the squatter.
        session = svc_env
        parent = _make_parent(session, source_order_id="UAT-207")
        squatter = Order(
            order_id=str(uuid.uuid4()),
            source_account="vfs-account",
            source_order_id="RE-1-UAT-207",
            order_data={"items": []},
            status=OrderStatus.RECEIVED,
            store_id="store-1",
            type=OrderType.BASE_CARD,
            is_active=True,
        )
        session.add(squatter)
        session.commit()
        monkeypatch.setattr(order_service, "check_duplicate", lambda *a, **kw: squatter)
        with pytest.raises(ReorderConflictError, match="already taken"):
            _reorder(session, parent)


# ---------------------------------------------------------------------------
# notify_oms / notify_vfs guard
# ---------------------------------------------------------------------------

@pytest.fixture(name="notify_env")
def notify_env_fixture(monkeypatch):
    """In-memory engine wired into the notifications task module."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(notifications_tasks, "engine", engine)
    with Session(engine) as session:
        yield session
    SQLModel.metadata.drop_all(engine)


def _outbound_log(session, order, source="OMS"):
    log = WebhookLog(
        direction=WebhookDirection.OUTBOUND,
        source=source,
        order_id=order.order_id,
        source_order_id=order.source_order_id,
        event_status=OrderStatus.VALIDATED.value,
        payload={"orderNo": order.source_order_id},
        process_status=WebhookProcessStatus.RECEIVED,
    )
    session.add(log)
    session.commit()
    session.refresh(log)
    return log


class TestNotifyGuard:
    def test_notify_oms_skips_reorder_without_calling_oms(self, notify_env, monkeypatch):
        session = notify_env
        order = _make_parent(
            session, source_order_id="RE-1-ROOT-N1", order_type=OrderType.REWORK,
        )
        log = _outbound_log(session, order, source="OMS")

        # The OMS transport must never be reached for a rework.
        def _fail(*a, **kw):
            raise AssertionError("OMS transport called for a rework order")
        monkeypatch.setattr(notifications_tasks.oms_service, "update_order_status", _fail)

        assert notify_oms(
            webhook_log_id=log.id, order_id=order.order_id,
            event_status="dataready",
        ) is True
        session.refresh(log)
        assert log.process_status == WebhookProcessStatus.SKIPPED
        assert "rework" in (log.details or "").lower()

    def test_notify_vfs_skips_reorder_without_calling_vfs(self, notify_env, monkeypatch):
        session = notify_env
        order = _make_parent(
            session, source_order_id="RE-1-ROOT-N2", order_type=OrderType.REWORK,
        )
        log = _outbound_log(session, order, source="VFS")

        def _fail(*a, **kw):
            raise AssertionError("VFS transport called for a rework order")
        monkeypatch.setattr(notifications_tasks.vfs_service, "send_status_postback", _fail)

        assert notify_vfs(
            webhook_log_id=log.id, order_id=order.order_id,
            event_status="dataready",
        ) is True
        session.refresh(log)
        assert log.process_status == WebhookProcessStatus.SKIPPED
        assert "rework" in (log.details or "").lower()


# ---------------------------------------------------------------------------
# Platform endpoint
# ---------------------------------------------------------------------------

@pytest.fixture(name="api_client")
def api_client_fixture(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    from app.tasks.notifications import notify_order_status_email
    monkeypatch.setattr(publish_order, "apply_async", lambda *a, **kw: None)
    monkeypatch.setattr(notify_order_status_email, "delay", lambda **kw: None)

    with Session(engine) as session:
        _add_skus(session)
        fake_editor = type("FakeEditor", (), {
            "id": 1, "username": "editor", "role": UserRole.EDITOR,
            "store_id": "store-1",
        })()
        app.dependency_overrides[get_session] = lambda: session
        app.dependency_overrides[require_editor_or_above] = lambda: fake_editor
        with patch("app.main.create_db_and_tables", lambda: None), TestClient(app) as client:
            yield client, session
        app.dependency_overrides.clear()


REORDER_URL = "/api/platform/orders/{order_id}/reorder"


class TestReorderEndpoint:
    def test_full_reorder_via_endpoint(self, api_client):
        client, session = api_client
        parent = _make_parent(session, source_order_id="UAT-300")
        resp = client.post(REORDER_URL.format(order_id=parent.order_id), json={})
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["sourceOrderId"] == "RE-1-UAT-300"
        assert body["parentSourceOrderId"] == "UAT-300"
        assert body["type"] == "rework"
        assert body["status"] == "received"
        order = session.exec(select(Order).where(
            Order.order_id == body["orderId"]
        )).one()
        assert order.type == OrderType.REWORK
        assert order.order_data["rework"]["created_by"] == "editor"

    def test_partial_reorder_via_endpoint(self, api_client):
        client, session = api_client
        parent = _make_parent(session, source_order_id="UAT-301")
        resp = client.post(REORDER_URL.format(order_id=parent.order_id), json={
            "items": [{"sourceItemId": "A1", "quantity": 2}],
        })
        assert resp.status_code == 200
        order = session.exec(select(Order).where(
            Order.order_id == resp.json()["orderId"]
        )).one()
        assert len(order.order_data["items"]) == 1
        assert order.order_data["items"][0]["quantity"] == 2

    def test_ship_to_override_via_endpoint(self, api_client):
        client, session = api_client
        parent = _make_parent(session, source_order_id="UAT-302")
        resp = client.post(REORDER_URL.format(order_id=parent.order_id), json={
            "shipTo": {
                "name": "Jane", "address1": "9 Oak Ave", "town": "Boston",
                "postcode": "02101", "isoCountry": "US",
            },
        })
        assert resp.status_code == 200
        order = session.exec(select(Order).where(
            Order.order_id == resp.json()["orderId"]
        )).one()
        delivery = session.exec(select(Address).where(
            Address.order_id == order.order_id,
            Address.type == AddressType.DELIVERY,
        )).one()
        assert delivery.city == "Boston"

    def test_unknown_order_404(self, api_client):
        client, _ = api_client
        resp = client.post(REORDER_URL.format(order_id="no-such-id"), json={})
        assert resp.status_code == 404

    def test_wrong_status_409(self, api_client):
        client, session = api_client
        parent = _make_parent(
            session, source_order_id="UAT-303", status=OrderStatus.PROCESSING,
        )
        resp = client.post(REORDER_URL.format(order_id=parent.order_id), json={})
        assert resp.status_code == 409
        assert "cannot be reworked" in resp.json()["detail"]

    def test_parallel_card_400(self, api_client):
        client, session = api_client
        parent = _make_parent(
            session, source_order_id="UAT-304", order_type=OrderType.PARALLEL_CARD,
        )
        resp = client.post(REORDER_URL.format(order_id=parent.order_id), json={})
        assert resp.status_code == 400
        assert "parallel-card" in resp.json()["detail"]

    def test_reorder_parent_400(self, api_client):
        client, session = api_client
        parent = _make_parent(session, source_order_id="UAT-309")
        rework = _reorder(session, parent)
        resp = client.post(REORDER_URL.format(order_id=rework.order_id), json={})
        assert resp.status_code == 400
        body = resp.json()
        assert "is itself a rework" in body["detail"]
        # The error points back at the original base order for a redo.
        assert "UAT-309" in body["detail"]

    def test_quantity_over_limit_400(self, api_client):
        client, session = api_client
        parent = _make_parent(session, source_order_id="UAT-305")
        resp = client.post(REORDER_URL.format(order_id=parent.order_id), json={
            "items": [{"sourceItemId": "A1", "quantity": 99}],
        })
        assert resp.status_code == 400
        assert "between 1 and" in resp.json()["detail"]

    def test_selector_with_both_identifiers_422(self, api_client):
        client, session = api_client
        parent = _make_parent(session, source_order_id="UAT-306")
        resp = client.post(REORDER_URL.format(order_id=parent.order_id), json={
            "items": [{"sourceItemId": "A1", "itemIndex": 0, "quantity": 1}],
        })
        assert resp.status_code == 422

    def test_ship_to_missing_required_field_422(self, api_client):
        client, session = api_client
        parent = _make_parent(session, source_order_id="UAT-307")
        resp = client.post(REORDER_URL.format(order_id=parent.order_id), json={
            "shipTo": {"name": "Jane"},  # address1/town/postcode/isoCountry missing
        })
        assert resp.status_code == 422

    def test_editor_scoped_to_other_store_404(self, api_client):
        client, session = api_client
        parent = _make_parent(session, source_order_id="UAT-308", store_id="store-2")
        resp = client.post(REORDER_URL.format(order_id=parent.order_id), json={})
        assert resp.status_code == 404
