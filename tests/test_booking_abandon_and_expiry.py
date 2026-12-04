import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from bson import ObjectId
from fastapi.testclient import TestClient

from app.main import app
from app.api.deps import get_current_user


def _mock_tx_cm():
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=None)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def test_cancel_pending_unpaid_booking_releases_inventory_and_seats():
    booking_oid = ObjectId()
    ticket_oid = ObjectId()
    event_oid = ObjectId()
    user_doc = {"email": "attendee@example.com", "role": "USER"}

    booking_doc = {
        "_id": booking_oid,
        "booking_reference": "BKG-ABANDON01",
        "event_id": str(event_oid),
        "ticket_id": str(ticket_oid),
        "items": [{"ticket_id": str(ticket_oid), "quantity": 3}],
        "quantity": 3,
        "seats": ["A-01", "A-02", "A-03"],
        "user_email": "attendee@example.com",
        "payment_method": "ONLINE",
        "booking_status": "PENDING",
        "payment_status": "PENDING",
        "provider_order_id": "order_RealTest123",
    }

    fake_rzp_client = MagicMock()
    fake_rzp_client.order.payments.return_value = {"items": []}

    mock_booking_col = MagicMock()
    mock_booking_col.find_one = AsyncMock(return_value=booking_doc)
    mock_booking_col.update_one = AsyncMock(return_value=MagicMock(modified_count=1))

    mock_ticket_col = MagicMock()
    mock_ticket_col.update_one = AsyncMock(return_value=MagicMock(modified_count=1))

    app.dependency_overrides[get_current_user] = lambda: user_doc
    try:
        with (
            patch("app.api.routes.bookings.booking_collection", mock_booking_col),
            patch("app.api.routes.bookings.ticket_collection", mock_ticket_col),
            patch("app.api.routes.bookings.database_transaction", side_effect=_mock_tx_cm),
            patch("app.api.routes.bookings.PaymentService.get_client", return_value=fake_rzp_client),
        ):
            client = TestClient(app)
            resp = client.post(f"/api/bookings/{booking_oid}/cancel-pending")

        assert resp.status_code == 200
        data = resp.json()
        assert data["cancelled"] is True
        assert data["confirmed"] is False
        assert data["status"] == "CANCELLED"
        assert data["released_seats"] == ["A-01", "A-02", "A-03"]

        # Must flip booking to CANCELLED / FAILED and restore ticket inventory (+3)
        update_args = mock_booking_col.update_one.call_args[0]
        assert update_args[1]["$set"]["booking_status"] == "CANCELLED"
        assert update_args[1]["$set"]["payment_status"] == "FAILED"
        mock_ticket_col.update_one.assert_awaited_once()
        ticket_inc = mock_ticket_col.update_one.call_args[0][1]["$inc"]
        assert ticket_inc == {"available": 3}
    finally:
        app.dependency_overrides.clear()


def test_cancel_pending_confirms_if_razorpay_already_captured():
    booking_oid = ObjectId()
    user_doc = {"email": "attendee@example.com", "role": "USER"}

    booking_doc = {
        "_id": booking_oid,
        "booking_reference": "BKG-CAPTURED01",
        "event_id": str(ObjectId()),
        "ticket_id": str(ObjectId()),
        "quantity": 2,
        "seats": ["B-01", "B-02"],
        "user_email": "attendee@example.com",
        "payment_method": "ONLINE",
        "booking_status": "PENDING",
        "payment_status": "PENDING",
        "provider_order_id": "order_RealCaptured1",
    }

    fake_rzp_client = MagicMock()
    fake_rzp_client.order.payments.return_value = {
        "items": [{"id": "pay_LiveCap123", "status": "captured"}]
    }

    mock_booking_col = MagicMock()
    mock_booking_col.find_one = AsyncMock(return_value=booking_doc)
    mock_booking_col.update_one = AsyncMock()

    app.dependency_overrides[get_current_user] = lambda: user_doc
    try:
        with (
            patch("app.api.routes.bookings.booking_collection", mock_booking_col),
            patch("app.api.routes.bookings.PaymentService.get_client", return_value=fake_rzp_client),
            patch(
                "app.services.payment_reconciliation.PaymentReconciliationService.confirm_booking_transactionally",
                new=AsyncMock(return_value={"status": "SUCCESS"}),
            ) as confirm_mock,
        ):
            client = TestClient(app)
            resp = client.post(f"/api/bookings/{booking_oid}/cancel-pending")

        assert resp.status_code == 200
        data = resp.json()
        assert data["cancelled"] is False
        assert data["confirmed"] is True
        assert data["status"] == "PAYMENT_CAPTURED"
        confirm_mock.assert_awaited_once()
        mock_booking_col.update_one.assert_not_called()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_reconcile_expires_unpaid_pending_booking_and_restores_inventory():
    from app.services.payment_reconciliation import PaymentReconciliationService

    booking_oid = ObjectId()
    ticket_oid = ObjectId()
    past_dt = datetime.now(timezone.utc) - timedelta(minutes=12)

    stale_booking = {
        "_id": booking_oid,
        "booking_reference": "BKG-STALE99",
        "ticket_id": str(ticket_oid),
        "items": [{"ticket_id": str(ticket_oid), "quantity": 4}],
        "quantity": 4,
        "payment_method": "ONLINE",
        "booking_status": "PENDING",
        "payment_status": "PENDING",
        "provider_order_id": "order_Unpaid123",
        "booked_at": past_dt,
        "expires_at": past_dt + timedelta(minutes=5),
    }

    fake_rzp_client = MagicMock()
    fake_rzp_client.order.payments.return_value = {"items": []}

    mock_booking_cursor = MagicMock()
    mock_booking_cursor.to_list = AsyncMock(return_value=[stale_booking])
    mock_reg_cursor = MagicMock()
    mock_reg_cursor.to_list = AsyncMock(return_value=[])

    mock_booking_col = MagicMock()
    mock_booking_col.find.return_value = mock_booking_cursor
    mock_booking_col.update_one = AsyncMock(return_value=MagicMock(modified_count=1))

    mock_reg_col = MagicMock()
    mock_reg_col.find.return_value = mock_reg_cursor

    mock_ticket_col = MagicMock()
    mock_ticket_col.update_one = AsyncMock(return_value=MagicMock(modified_count=1))

    with (
        patch("app.services.payment_reconciliation.booking_collection", mock_booking_col),
        patch("app.services.payment_reconciliation.competition_registration_collection", mock_reg_col),
        patch("app.services.payment_reconciliation.ticket_collection", mock_ticket_col),
        patch("app.services.payment_reconciliation.database_transaction", side_effect=_mock_tx_cm),
        patch("app.services.payment_reconciliation.PaymentService.get_client", return_value=fake_rzp_client),
    ):
        result = await PaymentReconciliationService.reconcile_pending_payments()

    assert result["expired_bookings"] == 1
    assert result["recovered_bookings"] == 0
    up_set = mock_booking_col.update_one.call_args[0][1]["$set"]
    assert up_set["booking_status"] == "EXPIRED"
    assert up_set["payment_status"] == "FAILED"
    mock_ticket_col.update_one.assert_awaited_once()
    assert mock_ticket_col.update_one.call_args[0][1]["$inc"] == {"available": 4}
