"""TI-57: parallel-card address updates (PUT /api/order/{order_id}).

Two bugs fixed for parallel-card orders:

1. ``sync_order_address`` queried OMS API-001 with the parallel card's own
   suffixed ``source_order_id`` (``{base}-{ver}_S{shippingNo}``) — real OMS
   answers 1004 (unknown order) and the DEBUG stage then falls back to the
   mock server's random address, which gets pushed to QPMN as a success.
   OMS only ever knows the base orderNo: the fetch must use the base
   prefix, the same convention as the validate-time fetch
   (tasks.orders._resolve_parallel_card_addresses).

2. The address-update path replaced ``order_data`` wholesale with the
   request body's payload. On a parallel card that body echoes the base
   order's items, clobbering this card's own (its PARALLEL sku replaced by
   the base's). Now a parallel card only takes ``shipments`` (the address
   baseline the sync compares against) from the body; regular orders keep
   the full replacement.
"""
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api import orders as orders_api
from app.core.auth_oneflow import verify_oneflow_auth, get_client_store_id
from app.core.database import get_session
from app.main import app
from app.models.order import Order, OrderStatus, OrderType
from app.services.oms import oms_service
from app.services.order import order_service


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture(name="svc_env")
def svc_env_fixture():
    """In-memory engine + session."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    SQLModel.metadata.drop_all(engine)


@pytest.fixture(name="client_session")
def client_session_fixture():
    """TestClient wired to a fresh in-memory DB, auth dependencies stubbed."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        app.dependency_overrides[get_session] = lambda: session
        app.dependency_overrides[verify_oneflow_auth] = lambda: None
        app.dependency_overrides[get_client_store_id] = lambda: None
        with patch("app.main.create_db_and_tables", lambda: None), TestClient(app) as client:
            yield client, session
        app.dependency_overrides.clear()


_PARALLEL_SKU = "TOPPS-63-5X88-9-45-PARALLEL"
_BASE_SKU = "TOPPS-63-5X88-9-45-SLIDE"
_PARALLEL_ID = "CN-db98038c-UAT202612011140210001-1_S1305593"
_BASE_ID = "CN-db98038c-UAT202612011140210001"
_OMS_ORDER_NO = "UAT202612011140210001"


def _make_order(
    session,
    *,
    source_order_id,
    order_type,
    status=OrderStatus.RECEIVED,
    store_id="store-1",
):
    order = Order(
        order_id=str(uuid.uuid4()),
        source_account="acct",
        source_order_id=source_order_id,
        destination={"name": "acct"},
        order_data={
            "sourceOrderId": source_order_id,
            "items": [{"sku": _PARALLEL_SKU, "sourceItemId": "P1", "quantity": 1}],
            "shipments": [
                {"shipTo": {"name": "John", "town": "NYC"}, "carrier": {"code": "fedex"}}
            ],
        },
        status=status,
        store_id=store_id,
        type=order_type,
    )
    session.add(order)
    session.commit()
    session.refresh(order)
    return order


# ---------------------------------------------------------------------------
# sync_order_address: OMS fetch key
# ---------------------------------------------------------------------------

class TestSyncOrderAddressFetchKey:
    def _run(self, session, order):
        captured = {}

        def fake_fetch(order_no, session_arg, store_id=None):
            captured["order_no"] = order_no
            return {"delivery": None, "billing": None}

        with patch.object(oms_service, "fetch_order_addresses", side_effect=fake_fetch):
            order_service.sync_order_address(session, order)
        return captured["order_no"]

    def test_parallel_card_queries_oms_with_bare_base_order_no(self, svc_env):
        # OMS API-001 only knows the bare OMS order number: the VFS store
        # prefix ("CN-db98038c-") AND the parallel-card suffix are stripped
        # (oms_order_no); querying with either the suffixed or prefixed id
        # 404s (1004) in real OMS.
        order = _make_order(svc_env, source_order_id=_PARALLEL_ID, order_type=OrderType.PARALLEL_CARD)
        assert self._run(svc_env, order) == _OMS_ORDER_NO

    def test_prefixed_order_queries_oms_with_bare_order_no(self, svc_env):
        order = _make_order(svc_env, source_order_id=_BASE_ID, order_type=OrderType.BASE_CARD)
        assert self._run(svc_env, order) == _OMS_ORDER_NO

    def test_hyphen_free_order_no_passes_through(self, svc_env):
        order = _make_order(svc_env, source_order_id=_OMS_ORDER_NO, order_type=OrderType.BASE_CARD)
        assert self._run(svc_env, order) == _OMS_ORDER_NO


class TestOmsInboundLookup:
    """OMS cancel/return submit their own bare order number; orders store
    the VFS-prefixed id — the exact-match lookup falls back to the
    prefix-insensitive suffix match."""

    def test_bare_oms_number_matches_prefixed_stored_order(self, svc_env):
        from app.api.oms import _find_active_orders_by_source_order_id
        session = svc_env
        order = _make_order(session, source_order_id=_BASE_ID, order_type=OrderType.BASE_CARD)

        found = _find_active_orders_by_source_order_id(session, _OMS_ORDER_NO)
        assert [o.order_id for o in found] == [order.order_id]

    def test_full_prefixed_id_exact_match_still_wins(self, svc_env):
        from app.api.oms import _find_active_orders_by_source_order_id
        session = svc_env
        order = _make_order(session, source_order_id=_BASE_ID, order_type=OrderType.BASE_CARD)

        found = _find_active_orders_by_source_order_id(session, _BASE_ID)
        assert [o.order_id for o in found] == [order.order_id]

    def test_unknown_order_number_returns_empty(self, svc_env):
        from app.api.oms import _find_active_orders_by_source_order_id
        _make_order(svc_env, source_order_id=_BASE_ID, order_type=OrderType.BASE_CARD)

        assert _find_active_orders_by_source_order_id(svc_env, "UAT999999999999999999") == []


# ---------------------------------------------------------------------------
# PUT /api/order/{order_id} address path: parallel-card order_data kept
# ---------------------------------------------------------------------------

def _address_update_body(source_order_id, *, items_sku):
    return {
        "destination": {"name": "acct"},
        "orderData": {
            "sourceOrderId": source_order_id,
            "items": [{"sku": items_sku, "sourceItemId": "body-1", "quantity": 2}],
            "shipments": [
                {"shipTo": {"name": "Jane", "town": "Boston", "isoCountry": "US"},
                 "carrier": {"code": "fedex"}}
            ],
        },
    }


def _stub_sync(return_value=None):
    return patch.object(
        orders_api.order_service, "sync_order_address",
        return_value=return_value or {"address_changed": False, "qpmn_updated": None, "qpmn_result": None},
    )


class TestAddressUpdateOrderData:
    def test_parallel_card_keeps_its_own_items(self, client_session):
        # The platform echoes the base order's payload (base sku) on a
        # parallel-card address update — this card's own items must survive.
        client, session = client_session
        order = _make_order(session, source_order_id=_PARALLEL_ID, order_type=OrderType.PARALLEL_CARD)

        with _stub_sync():
            resp = client.put(
                f"/api/order/{order.order_id}",
                json=_address_update_body(_PARALLEL_ID, items_sku=_BASE_SKU),
            )
        assert resp.status_code == 200

        session.refresh(order)
        items = order.order_data["items"]
        assert [i["sku"] for i in items] == [_PARALLEL_SKU]
        # Only the shipments (address baseline) are taken from the body.
        assert order.order_data["shipments"][0]["shipTo"]["town"] == "Boston"
        # Everything else keeps the stored order_data.
        assert order.order_data["sourceOrderId"] == _PARALLEL_ID

    def test_regular_order_still_replaces_order_data(self, client_session):
        client, session = client_session
        order = _make_order(session, source_order_id=_BASE_ID, order_type=OrderType.BASE_CARD)

        with _stub_sync():
            resp = client.put(
                f"/api/order/{order.order_id}",
                json=_address_update_body(_BASE_ID, items_sku=_BASE_SKU),
            )
        assert resp.status_code == 200

        session.refresh(order)
        items = order.order_data["items"]
        assert [i["sku"] for i in items] == [_BASE_SKU]
        assert order.order_data["shipments"][0]["shipTo"]["town"] == "Boston"
