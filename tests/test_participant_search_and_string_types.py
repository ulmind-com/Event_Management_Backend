import pytest
from datetime import datetime, timezone
from bson import ObjectId
from httpx import AsyncClient, ASGITransport
from app.main import app
from app.core.database import (
    competition_collection,
    competition_registration_collection,
    user_collection,
    admin_collection
)
from app.core.security import create_access_token


@pytest.mark.asyncio
async def test_participant_search_and_string_type_serialization():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        unique_id = str(ObjectId())
        admin_email = f"admin_search_{unique_id[:8]}@example.com"
        user_email = f"user_numphone_{unique_id[:8]}@example.com"

        # Create admin
        await admin_collection.insert_one({
            "email": admin_email,
            "name": "Super Admin",
            "role": "super_admin"
        })
        admin_token = create_access_token({"sub": admin_email, "type": "admin", "role": "super_admin"})
        admin_headers = {"Authorization": f"Bearer {admin_token}"}

        # Create user with integer phone number (simulating raw MongoDB numeric type)
        await user_collection.insert_one({
            "email": user_email,
            "name": "Numeric Phone User",
            "full_name": "Numeric Phone User",
            "phone_number": 9876543210,  # Int type!
            "phone": 9876543210,
            "role": "user"
        })

        # Create competition
        comp_res = await competition_collection.insert_one({
            "title": "Search Crash Verification Contest",
            "category": "Singing",
            "status": "PUBLISHED",
            "is_published": True,
            "created_at": datetime.now(timezone.utc)
        })
        comp_id = str(comp_res.inserted_id)

        # Create registration with numeric phone and reference
        reg_res = await competition_registration_collection.insert_one({
            "competition_id": comp_id,
            "user_email": user_email,
            "user_name": "Numeric Phone User",
            "user_phone": 9876543210,  # Int type!
            "registration_reference": "CRG-TESTNUM123",
            "status": "CONFIRMED",
            "payment_status": "PAID",
            "payment_method": "ONLINE",
            "fee": 100.0,
            "category": "Singing",
            "registered_at": datetime.now(timezone.utc).isoformat()
        })
        reg_id = str(reg_res.inserted_id)

        try:
            # 1. Fetch participants without search filter
            resp = await client.get(
                f"/api/admin/advanced-competitions/{comp_id}/participants",
                headers=admin_headers
            )
            assert resp.status_code == 200, f"Failed: {resp.text}"
            data = resp.json()
            assert "participants" in data
            assert len(data["participants"]) >= 1

            p = next(x for x in data["participants"] if x["_id"] == reg_id)

            # CRITICAL CHECK: In frontend, (p.user_phone || "").toLowerCase() is called.
            # If user_phone is int, this crashes frontend. It MUST be string!
            assert isinstance(p["user_phone"], str), f"Expected str, got {type(p['user_phone'])}"
            assert p["user_phone"] == "9876543210"
            assert isinstance(p["phone"], str)
            assert isinstance(p["phone_number"], str)
            assert isinstance(p["user_name"], str)
            assert isinstance(p["name"], str)
            assert isinstance(p["full_name"], str)
            assert isinstance(p["registration_reference"], str)
            assert isinstance(p["user_email"], str)
            assert isinstance(p["category"], str)
            assert isinstance(p["division"], str)

            # Test simulating frontend toLowerCase calls - MUST NOT THROW
            lower_phone = (p.get("user_phone") or "").lower()
            lower_name = (p.get("user_name") or "").lower()
            lower_ref = (p.get("registration_reference") or "").lower()
            lower_email = (p.get("user_email") or "").lower()
            assert "9876543210" in lower_phone
            assert "numeric" in lower_name

            # 2. Test searching by phone number (both full and prefix)
            search_resp = await client.get(
                f"/api/admin/advanced-competitions/{comp_id}/participants?search=98765",
                headers=admin_headers
            )
            assert search_resp.status_code == 200
            search_data = search_resp.json()
            assert any(x["_id"] == reg_id for x in search_data["participants"]), "Search by phone prefix failed"

            # 3. Test searching by name
            name_search_resp = await client.get(
                f"/api/admin/advanced-competitions/{comp_id}/participants?search=Numeric",
                headers=admin_headers
            )
            assert name_search_resp.status_code == 200
            name_data = name_search_resp.json()
            assert any(x["_id"] == reg_id for x in name_data["participants"]), "Search by name failed"

            # 4. Test searching with non-existent query (must return 0, NOT leak unrelated registrations)
            empty_resp = await client.get(
                f"/api/admin/advanced-competitions/{comp_id}/participants?search=nonexistentquery_xyz",
                headers=admin_headers
            )
            assert empty_resp.status_code == 200
            assert len(empty_resp.json()["participants"]) == 0

            # 5. Check attendance endpoint as well
            att_resp = await client.get(
                f"/api/admin/advanced-competitions/{comp_id}/attendance",
                headers=admin_headers
            )
            assert att_resp.status_code == 200
            att_data = att_resp.json()
            assert "all_participants" in att_data or "participants" in att_data
            p_list = att_data.get("all_participants") or att_data.get("participants")
            att_p = next(x for x in p_list if x["registration_id"] == reg_id)
            assert isinstance(att_p["user_phone"], str)
            assert att_p["user_phone"] == "9876543210"

        finally:
            # Clean up
            await competition_collection.delete_one({"_id": ObjectId(comp_id)})
            await competition_registration_collection.delete_one({"_id": ObjectId(reg_id)})
            await user_collection.delete_one({"email": user_email})
            await admin_collection.delete_one({"email": admin_email})
