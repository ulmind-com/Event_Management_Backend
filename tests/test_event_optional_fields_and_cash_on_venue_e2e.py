from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from bson import ObjectId
from httpx import ASGITransport, AsyncClient

from app.core.database import (
    admin_collection,
    booking_collection,
    event_collection,
    issued_ticket_collection,
    registration_collection,
    ticket_collection,
    user_collection,
)
from app.core.security import create_access_token
from app.main import app
from app.schemas.cms import ConnectWithUs, EventCreate


def test_event_optional_fields_schema_and_validation():
    ev = EventCreate(
        title="Kolkata Cultural Night",
        description="Grand music and dance show",
        date=(datetime.now(timezone.utc) + timedelta(days=10)).strftime("%Y-%m-%d"),
        venue="Science City Auditorium",
        capacity=200,
        price=499.0,
        youShouldKnow="  Gates open at 5:30 PM. Carry valid ID.  ",
        connect_with_us={
            "facebook": "https://facebook.com/upgradeevents",
            "instagram": "www.instagram.com/upgradeevents",
            "twitter": "https://x.com/upgradeevents",
            "linkedin": "https://www.linkedin.com/company/upgradeevents",
        },
        termsAndConditions="  No outside food or flash photography allowed.  ",
        cash_on_venue=False,
    )
    assert ev.you_should_know == "Gates open at 5:30 PM. Carry valid ID."
    assert ev.terms_and_conditions == "No outside food or flash photography allowed."
    assert ev.connect_with_us is not None
    assert ev.connect_with_us.facebook == "https://facebook.com/upgradeevents"
    assert ev.connect_with_us.instagram == "https://www.instagram.com/upgradeevents"
    assert ev.connect_with_us.twitter == "https://x.com/upgradeevents"
    assert ev.connect_with_us.linkedin == "https://www.linkedin.com/company/upgradeevents"
    assert ev.cash_on_venue_enabled is False

    # Reject dangerous XSS schemes in Connect With Us
    with pytest.raises(ValueError):
        ConnectWithUs(facebook="javascript:alert(1)")

    # Minimal legacy payload preserves default Cash on Venue ON and None optional fields
    minimal = EventCreate(
        title="Legacy Event",
        description="Standard event",
        date="2027-01-15",
        venue="Netaji Indoor Stadium",
    )
    assert minimal.cash_on_venue_enabled is True
    assert minimal.you_should_know is None
    assert minimal.connect_with_us is None
    assert minimal.terms_and_conditions is None


@pytest.mark.asyncio
async def test_event_optional_fields_and_cash_on_venue_toggle_e2e():
    """
    End-to-End Test:
    1. Admin creates Event A with You Should Know, Connect With Us (FB, IG, Twitter, LinkedIn),
       Terms & Conditions, and Cash on Venue = OFF.
    2. Admin creates Event B with default/minimal fields (Cash on Venue = ON).
    3. Admin & Public Event endpoints expose all 3 optional fields & cash_on_venue_enabled accurately.
    4. User booking / registration with payment_method='CASH' or 'OFFLINE' is BLOCKED (400) for Event A,
       while SUCCEEDS (200) for Event B.
    5. Admin toggles Cash on Venue ON via PATCH /api/admin/events/{id}/cash-on-venue -> CASH booking now succeeds.
    6. Admin updates Event A via PUT /api/admin/events/{id} -> updates you_should_know, turns Cash on Venue OFF,
       preserves connect_with_us & terms_and_conditions, and blocks CASH bookings again.
    """
    uid = str(ObjectId())[:8]
    admin_email = f"admin_ev_{uid}@upgradetalentsindia.in"
    user1_email = f"buyer1_ev_{uid}@example.com"
    user2_email = f"buyer2_ev_{uid}@example.com"
    created_event_ids = []

    try:
        await admin_collection.insert_one({"email": admin_email, "name": "Event Admin", "role": "super_admin"})
        for idx, em in enumerate((user1_email, user2_email)):
            await user_collection.insert_one({
                "email": em,
                "name": f"Buyer {idx+1}",
                "full_name": f"Event Buyer {idx+1}",
                "phone_number": f"983000001{idx}",
                "parent_phone_number": f"983000002{idx}",
                "address": "Kolkata, India",
                "date_of_birth": "2000-06-15",
                "role": "USER",
                "is_verified": True,
                "registration_complete": True,
                "is_profile_completed": True,
                "profile_completed": True,
            })

        admin_headers = {"Authorization": f"Bearer {create_access_token({'sub': admin_email, 'type': 'admin', 'role': 'super_admin'})}"}
        u1_headers = {"Authorization": f"Bearer {create_access_token({'sub': user1_email, 'type': 'user'})}"}
        u2_headers = {"Authorization": f"Bearer {create_access_token({'sub': user2_email, 'type': 'user'})}"}

        future_date = (datetime.now(timezone.utc) + timedelta(days=12)).strftime("%Y-%m-%d")
        reg_deadline = (datetime.now(timezone.utc) + timedelta(days=8)).isoformat()

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # 1. Create Event A (Cash on Venue OFF + 3 optional fields)
            ev1_payload = {
                "title": f"Mega Live Concert {uid}",
                "description": "Live musical night in Kolkata",
                "date": future_date,
                "time": "18:00",
                "venue": "Nazrul Mancha",
                "capacity": 100,
                "price": 500.0,
                "categories": [{"name": "VIP", "price": 500.0, "capacity": 100}],
                "registration_deadline": reg_deadline,
                "is_published": True,
                "is_visible": True,
                "registration_enabled": True,
                "ticket_enabled": True,
                "you_should_know": "Parking is limited. Arrive 30 mins early.",
                "connect_with_us": {
                    "facebook": "https://facebook.com/eventora",
                    "instagram": "https://instagram.com/eventora",
                    "twitter": "https://twitter.com/eventora",
                    "linkedin": "https://linkedin.com/company/eventora",
                },
                "terms_and_conditions": "Tickets once booked are non-refundable and non-transferable.",
                "cash_on_venue_enabled": False,
            }
            r_ev1 = await ac.post("/api/admin/events", json=ev1_payload, headers=admin_headers)
            assert r_ev1.status_code == 200, f"Create Event A failed: {r_ev1.text}"
            ev1 = r_ev1.json()
            ev1_id = ev1["_id"]
            created_event_ids.append(ev1_id)
            assert ev1["you_should_know"] == ev1_payload["you_should_know"]
            assert ev1["terms_and_conditions"] == ev1_payload["terms_and_conditions"]
            assert ev1["connect_with_us"]["facebook"] == "https://facebook.com/eventora"
            assert ev1["connect_with_us"]["instagram"] == "https://instagram.com/eventora"
            assert ev1["connect_with_us"]["twitter"] == "https://twitter.com/eventora"
            assert ev1["connect_with_us"]["linkedin"] == "https://linkedin.com/company/eventora"
            assert ev1["cash_on_venue_enabled"] is False
            assert ev1["cash_on_venue"] is False

            # 2. Create Event B (default minimal payload -> Cash on Venue ON by default)
            ev2_payload = {
                "title": f"Open Mic Night {uid}",
                "description": "Standup and poetry",
                "date": future_date,
                "venue": "Gyan Manch",
                "capacity": 80,
                "price": 250.0,
                "categories": [{"name": "Regular", "price": 250.0, "capacity": 80}],
                "registration_deadline": reg_deadline,
                "is_published": True,
                "is_visible": True,
                "registration_enabled": True,
                "ticket_enabled": True,
            }
            r_ev2 = await ac.post("/api/admin/events", json=ev2_payload, headers=admin_headers)
            assert r_ev2.status_code == 200, f"Create Event B failed: {r_ev2.text}"
            ev2 = r_ev2.json()
            ev2_id = ev2["_id"]
            created_event_ids.append(ev2_id)
            assert ev2["cash_on_venue_enabled"] is True
            assert ev2["you_should_know"] is None
            assert ev2["terms_and_conditions"] is None

            # 3. Verify public & admin event GET endpoints return new fields cleanly
            r_pub1 = await ac.get(f"/api/activities/events/{ev1_id}")
            assert r_pub1.status_code == 200
            pub1 = r_pub1.json()
            assert pub1["you_should_know"] == ev1_payload["you_should_know"]
            assert pub1["terms_and_conditions"] == ev1_payload["terms_and_conditions"]
            assert pub1["connect_with_us"]["linkedin"] == "https://linkedin.com/company/eventora"
            assert pub1["cash_on_venue_enabled"] is False

            r_adm1 = await ac.get(f"/api/admin/events/{ev1_id}", headers=admin_headers)
            assert r_adm1.status_code == 200
            assert r_adm1.json()["cash_on_venue_enabled"] is False

            # 4. Event A has Cash on Venue OFF -> CASH & OFFLINE bookings MUST be rejected with 400
            for pm in ("CASH", "OFFLINE"):
                r_blk_bkg = await ac.post(
                    "/api/bookings/",
                    json={"event_id": ev1_id, "category": "VIP", "quantity": 1, "payment_method": pm},
                    headers=u1_headers,
                )
                assert r_blk_bkg.status_code == 400, f"Expected 400 for {pm}: {r_blk_bkg.text}"
                assert "cash on venue" in r_blk_bkg.json()["detail"].lower()

            # Registration endpoint with CASH MUST also be rejected for Event A
            r_blk_reg = await ac.post(
                "/api/registrations/",
                json={"activity_id": ev1_id, "activity_type": "event", "category": "VIP", "payment_method": "CASH"},
                headers=u1_headers,
            )
            assert r_blk_reg.status_code == 400
            assert "cash on venue" in r_blk_reg.json()["detail"].lower()

            # Verify Event A ticket stock stayed 100
            t1 = await ticket_collection.find_one({"event_id": ev1_id})
            assert t1["available"] == 100

            # 5. Event B has Cash on Venue ON -> CASH booking MUST succeed (with background task mocked)
            with patch("app.api.routes.bookings.generate_tickets", new=AsyncMock()):
                r_ok_ev2 = await ac.post(
                    "/api/bookings/",
                    json={"event_id": ev2_id, "category": "Regular", "quantity": 1, "payment_method": "CASH"},
                    headers=u1_headers,
                )
                assert r_ok_ev2.status_code == 200, f"Event B CASH booking failed: {r_ok_ev2.text}"
                assert r_ok_ev2.json()["payment_method"] == "CASH"
                assert r_ok_ev2.json()["booking_status"] == "CONFIRMED"

            # 6. Admin toggles Cash on Venue ON for Event A -> CASH booking succeeds
            r_toggle_on = await ac.patch(
                f"/api/admin/events/{ev1_id}/cash-on-venue",
                json={"cash_on_venue_enabled": True},
                headers=admin_headers,
            )
            assert r_toggle_on.status_code == 200
            assert r_toggle_on.json()["cash_on_venue_enabled"] is True

            with patch("app.api.routes.bookings.generate_tickets", new=AsyncMock()):
                r_ok_ev1 = await ac.post(
                    "/api/bookings/",
                    json={"event_id": ev1_id, "category": "VIP", "quantity": 1, "payment_method": "CASH"},
                    headers=u1_headers,
                )
                assert r_ok_ev1.status_code == 200, f"Event A CASH booking failed after toggle ON: {r_ok_ev1.text}"
                assert r_ok_ev1.json()["payment_method"] == "CASH"

            # 7. Admin updates via PUT /api/admin/events/{id}: update you_should_know & turn Cash on Venue OFF
            r_put = await ac.put(
                f"/api/admin/events/{ev1_id}",
                json={
                    "you_should_know": "Updated: Valid Govt ID required at gate.",
                    "cash_on_venue_enabled": False,
                },
                headers=admin_headers,
            )
            assert r_put.status_code == 200, r_put.text
            put_data = r_put.json()
            assert put_data["you_should_know"] == "Updated: Valid Govt ID required at gate."
            assert put_data["terms_and_conditions"] == ev1_payload["terms_and_conditions"]
            assert put_data["connect_with_us"]["twitter"] == "https://twitter.com/eventora"
            assert put_data["cash_on_venue_enabled"] is False

            # Buyer 2 trying CASH on Event A after OFF toggle -> blocked again
            r_blk2 = await ac.post(
                "/api/bookings/",
                json={"event_id": ev1_id, "category": "VIP", "quantity": 1, "payment_method": "CASH"},
                headers=u2_headers,
            )
            assert r_blk2.status_code == 400
            assert "cash on venue" in r_blk2.json()["detail"].lower()
    finally:
        for eid in created_event_ids:
            if ObjectId.is_valid(str(eid)):
                await event_collection.delete_one({"_id": ObjectId(str(eid))})
            await ticket_collection.delete_many({"event_id": {"$in": [str(eid), ObjectId(str(eid))] if ObjectId.is_valid(str(eid)) else [str(eid)]}})
            await booking_collection.delete_many({"event_id": {"$in": [str(eid), ObjectId(str(eid))] if ObjectId.is_valid(str(eid)) else [str(eid)]}})
            await issued_ticket_collection.delete_many({"event_id": {"$in": [str(eid), ObjectId(str(eid))] if ObjectId.is_valid(str(eid)) else [str(eid)]}})
            await registration_collection.delete_many({"activity_id": str(eid)})
        await user_collection.delete_many({"email": {"$in": [user1_email, user2_email]}})
        await admin_collection.delete_many({"email": admin_email})
