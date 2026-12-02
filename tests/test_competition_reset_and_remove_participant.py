import pytest
from datetime import datetime, timezone
from bson import ObjectId
from httpx import AsyncClient, ASGITransport

from app.main import app
from app.core.database import (
    admin_collection,
    audience_vote_collection,
    competition_collection,
    competition_registration_collection,
    competition_submission_collection,
    judge_score_collection,
    leaderboard_result_collection,
)
from app.core.security import create_access_token


@pytest.mark.asyncio
async def test_remove_participant_and_reset_competition_data():
    transport = ASGITransport(app=app)
    unique_id = str(ObjectId())
    admin_email = f"admin_reset_{unique_id[:8]}@example.com"
    comp_id = None
    reg_a_id = None
    reg_b_id = None

    try:
        await admin_collection.insert_one({
            "email": admin_email,
            "name": "Reset Tester",
            "role": "super_admin",
        })
        token = create_access_token({"sub": admin_email, "type": "admin", "role": "super_admin"})
        headers = {"Authorization": f"Bearer {token}"}

        comp_res = await competition_collection.insert_one({
            "title": f"Reset Test Comp {unique_id[:6]}",
            "category": "Senior",
            "status": "PUBLISHED",
            "is_published": True,
            "current_participants": 2,
            "created_at": datetime.now(timezone.utc),
        })
        comp_id = str(comp_res.inserted_id)

        email_a = f"test_a_{unique_id[:6]}@example.com"
        email_b = f"test_b_{unique_id[:6]}@example.com"

        reg_a = await competition_registration_collection.insert_one({
            "competition_id": comp_id,
            "user_email": email_a,
            "user_name": "Dummy A",
            "category": "Senior",
            "status": "CONFIRMED",
            "payment_status": "PAID",
            "registered_at": datetime.now(timezone.utc),
        })
        reg_b = await competition_registration_collection.insert_one({
            "competition_id": comp_id,
            "user_email": email_b,
            "user_name": "Real B",
            "category": "Senior",
            "status": "CONFIRMED",
            "payment_status": "PAID",
            "is_present": True,
            "attendance_status": "PRESENT",
            "stage_status": "COMPLETED",
            "is_on_stage": True,
            "round_status": "QUALIFIED",
            "qualified_rounds": [1, 2],
            "registered_at": datetime.now(timezone.utc),
        })
        reg_a_id = str(reg_a.inserted_id)
        reg_b_id = str(reg_b.inserted_id)

        sub_a = await competition_submission_collection.insert_one({
            "competition_id": comp_id,
            "registration_id": reg_a_id,
            "user_email": email_a,
            "status": "SUBMITTED",
        })
        sub_b = await competition_submission_collection.insert_one({
            "competition_id": comp_id,
            "registration_id": reg_b_id,
            "user_email": email_b,
            "status": "SUBMITTED",
        })

        await judge_score_collection.insert_many([
            {"competition_id": comp_id, "submission_id": str(sub_a.inserted_id), "participant_id": email_a, "total_score": 80},
            {"competition_id": comp_id, "submission_id": str(sub_b.inserted_id), "participant_id": email_b, "total_score": 90},
        ])
        await audience_vote_collection.insert_many([
            {"competition_id": comp_id, "participant_id": email_a, "voter_email": "v1@example.com", "voting_power": 1},
            {"competition_id": comp_id, "participant_id": email_b, "voter_email": "v2@example.com", "voting_power": 1},
        ])
        await leaderboard_result_collection.insert_many([
            {"competition_id": comp_id, "participant_id": email_a, "submission_id": str(sub_a.inserted_id), "final_score": 80, "rank": 2},
            {"competition_id": comp_id, "participant_id": email_b, "submission_id": str(sub_b.inserted_id), "final_score": 90, "rank": 1},
        ])

        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Remove only Dummy A
            del_res = await client.delete(
                f"/api/admin/advanced-competitions/{comp_id}/participants/{reg_a_id}",
                headers=headers,
            )
            assert del_res.status_code == 200, del_res.text
            assert del_res.json()["remaining_participants"] == 1

            assert await competition_registration_collection.count_documents({"competition_id": comp_id}) == 1
            assert await competition_submission_collection.count_documents({"competition_id": comp_id}) == 1
            assert await judge_score_collection.count_documents({"competition_id": comp_id}) == 1
            assert await audience_vote_collection.count_documents({"competition_id": comp_id}) == 1
            assert await leaderboard_result_collection.count_documents({"competition_id": comp_id}) == 1

            # 2. Clear only leaderboard/votes/scores while preserving Real B registration
            lb_reset_res = await client.post(
                f"/api/admin/advanced-competitions/{comp_id}/reset-data",
                json={"clear_registrations": False},
                headers=headers,
            )
            assert lb_reset_res.status_code == 200, lb_reset_res.text
            assert await competition_registration_collection.count_documents({"competition_id": comp_id}) == 1
            assert await competition_submission_collection.count_documents({"competition_id": comp_id}) == 1
            assert await judge_score_collection.count_documents({"competition_id": comp_id}) == 0
            assert await audience_vote_collection.count_documents({"competition_id": comp_id}) == 0
            assert await leaderboard_result_collection.count_documents({"competition_id": comp_id}) == 0
            reg_b_after = await competition_registration_collection.find_one({"_id": ObjectId(reg_b_id)})
            assert reg_b_after is not None
            assert reg_b_after.get("is_present") is False
            assert reg_b_after.get("attendance_status") is None
            assert reg_b_after.get("stage_status") is None
            assert reg_b_after.get("is_on_stage") is False
            assert reg_b_after.get("qualified_rounds") is None
            comp_mid = await competition_collection.find_one({"_id": ObjectId(comp_id)})
            assert comp_mid is not None and comp_mid.get("current_participants") == 1
            assert comp_mid.get("score_visible_for_public") is False

            # Public leaderboard hides 0-score / 0-vote contestants when voting is closed
            pub_lb = await client.get(f"/api/v1/competitions/{comp_id}/leaderboard")
            assert pub_lb.status_code == 200, pub_lb.text
            assert pub_lb.json()["leaderboard"] == []

            # 3. Full reset clears all registrations too
            full_reset_res = await client.post(
                f"/api/admin/advanced-competitions/{comp_id}/reset-data",
                json={"clear_registrations": True},
                headers=headers,
            )
            assert full_reset_res.status_code == 200, full_reset_res.text
            assert await competition_registration_collection.count_documents({"competition_id": comp_id}) == 0
            comp_doc = await competition_collection.find_one({"_id": ObjectId(comp_id)})
            assert comp_doc is not None and comp_doc.get("current_participants") == 0
    finally:
        await admin_collection.delete_many({"email": admin_email})
        if comp_id:
            await competition_collection.delete_many({"_id": ObjectId(comp_id)})
            await competition_registration_collection.delete_many({"competition_id": comp_id})
            await competition_submission_collection.delete_many({"competition_id": comp_id})
            await judge_score_collection.delete_many({"competition_id": comp_id})
            await audience_vote_collection.delete_many({"competition_id": comp_id})
            await leaderboard_result_collection.delete_many({"competition_id": comp_id})
