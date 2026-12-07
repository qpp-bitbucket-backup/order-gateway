"""Unit tests for the VFS SiteFlow cancel endpoint's sourceOrderId resolution.

PUT /api/order/{source_account}/{source_order_id}/cancel resolves its target
in two steps (see app.api.orders._find_order_for_vfs_cancel): the id is
matched exactly first (legacy rows store the full ``<OMS no>_S<shipment>``
id); when nothing matches, the main part (suffix stripped — current orders
are stored under the OMS order number) is tried, and the found order must
carry the submitted id in ``order_data.sourceOrderId`` before the cancel
proceeds — a mismatch means a different shipment's order must not be
cancelled.
"""
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api import orders as orders_api
from app.core.auth_oneflow import verify_oneflow_auth, get_client_store_id
from app.core.database import get_session
from app.main import app
from app.models.order import Order, OrderStatus
from app.services.order import OrderNotCancellableError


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


FULL_ID = "UAT202612021334050001_S0000001"
MAIN_ID = "UAT202612021334050001"
OTHER_SHIPMENT_ID = "UAT202612021334050001_S1000021"


def _add_order(session, *, source_order_id, status, data_source_order_id):
    order = Order(
        order_id=f"ord-{data_source_order_id}-{status.value}",
        source_account="uat-test",
        source_order_id=source_order_id,
        status=status,
        order_data={"sourceOrderId": data_source_order_id},
    )
    session.add(order)
    session.commit()
    return order


def _cancel(client, source_order_id=FULL_ID):
    return client.put(f"/api/order/uat-test/{source_order_id}/cancel")


def _fake_cancel(session_arg, order, initiated_by=None):
    order.status = OrderStatus.CANCELLED
    return order


def test_exact_match_cancels(client_session):
    # Legacy row stored under the full id — the exact match wins.
    client, session = client_session
    order = _add_order(session, source_order_id=FULL_ID, status=OrderStatus.PENDING,
                       data_source_order_id=FULL_ID)
    with patch.object(orders_api.order_service, "cancel_order", side_effect=_fake_cancel) as mock:
        resp = _cancel(client)
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    assert mock.call_args.args[1].order_id == order.order_id


def test_main_part_match_with_consistent_data_cancels(client_session):
    # Current layout: the row is stored under the main part, the raw VFS
    # submission (with the shipment suffix) lives in order_data.
    client, session = client_session
    order = _add_order(session, source_order_id=MAIN_ID, status=OrderStatus.PENDING,
                       data_source_order_id=FULL_ID)
    with patch.object(orders_api.order_service, "cancel_order", side_effect=_fake_cancel) as mock:
        resp = _cancel(client)
    assert resp.status_code == 200
    assert mock.call_args.args[1].order_id == order.order_id


def test_main_part_match_with_inconsistent_data_is_not_found(client_session):
    # The live order belongs to another shipment (design change created a
    # new shipment order) — the cancel must not touch it.
    client, session = client_session
    _add_order(session, source_order_id=MAIN_ID, status=OrderStatus.PROCESSING,
               data_source_order_id=OTHER_SHIPMENT_ID)
    with patch.object(orders_api.order_service, "cancel_order", side_effect=_fake_cancel) as mock:
        resp = _cancel(client)
    assert resp.status_code == 404
    assert resp.json()["error"]["name"] == "NotFound"
    mock.assert_not_called()


def test_no_match_at_all_is_not_found(client_session):
    client, _ = client_session
    with patch.object(orders_api.order_service, "cancel_order", side_effect=_fake_cancel) as mock:
        resp = _cancel(client)
    assert resp.status_code == 404
    assert resp.json()["error"]["name"] == "NotFound"
    mock.assert_not_called()


def test_main_part_already_cancelled_consistent_keeps_409(client_session):
    # Retry of a cancel whose (consistent) order is already cancelled keeps
    # the historical 409 "status does not allow cancellation".
    client, session = client_session
    _add_order(session, source_order_id=MAIN_ID, status=OrderStatus.CANCELLED,
               data_source_order_id=FULL_ID)
    with patch.object(
        orders_api.order_service, "cancel_order",
        side_effect=OrderNotCancellableError(
            "Cannot cancel order with status 'cancelled'."
        ),
    ):
        resp = _cancel(client)
    assert resp.status_code == 409
    assert resp.json()["error"]["name"] == "Conflict"


def test_printready_order_cancel_rejected_409(client_session):
    # TI-88: once QPMN has reviewed the order (printready/printed/produced),
    # the VFS cancel API must 409 — only the OMS cancel API may cancel from
    # this point on (see TestVfsCancelBlockedAfterReview in
    # test_order_service_helpers.py for the underlying cancel_order logic).
    client, session = client_session
    _add_order(session, source_order_id=MAIN_ID, status=OrderStatus.PRINTREADY,
               data_source_order_id=FULL_ID)
    with patch.object(
        orders_api.order_service, "cancel_order",
        side_effect=OrderNotCancellableError(
            "Cannot cancel order with status 'printready' via VFS API; use OMS cancel API."
        ),
    ) as mock:
        resp = _cancel(client)
    assert resp.status_code == 409
    assert resp.json()["error"]["name"] == "Conflict"
    assert mock.call_args.kwargs.get("initiated_by") == "vfs"


def test_live_other_shipment_shields_cancelled_predecessor(client_session):
    # Design-change aftermath: old shipment's order is cancelled, a new
    # shipment's live order shares the main part. Cancelling the OLD
    # shipment id resolves the live row first, fails the consistency check
    # and reports 404 — the new shipment's order is never touched.
    client, session = client_session
    _add_order(session, source_order_id=MAIN_ID, status=OrderStatus.CANCELLED,
               data_source_order_id=FULL_ID)
    _add_order(session, source_order_id=MAIN_ID, status=OrderStatus.PROCESSING,
               data_source_order_id=OTHER_SHIPMENT_ID)
    with patch.object(orders_api.order_service, "cancel_order", side_effect=_fake_cancel) as mock:
        resp = _cancel(client)
    assert resp.status_code == 404
    assert resp.json()["error"]["name"] == "NotFound"
    mock.assert_not_called()
