import pytest
from datetime import datetime, timezone, timedelta
from bson import ObjectId
from httpx import AsyncClient, ASGITransport

from app.main import app
from app.core.database import (
    competition_collection,
    competition_submission_collection,
    audience_vote_collection,
    user_collection,
)
from app.core.security import create_access_token


@pytest.mark.asyncio
async def test_vote_unvote_toggle_my_votes_and_guards_e2e():
    uid = str(ObjectId())[:8]
    artist_email = f"artist_unvote_{uid}@example.com"
    voter_email = f"voter_unvote_{uid}@example.com"
    paid_voter_email = f"paid_voter_unvote_{uid}@example.com"
    comp_id = None
    sub_id = None

    now = datetime.now(timezone.utc)
    try:
        for idx, (em, name) in enumerate([
            (artist_email, "Artist Unvote"),
            (voter_email, "Voter Unvote"),
            (paid_voter_email, "Paid Voter"),
        ]):
            await user_collection.insert_one({
                "email": em,
                "name": name,
                "full_name": name,
                "phone_number": f"987659000{idx}",
                "parent_phone_number": f"987658000{idx}",
                "address": "Kolkata, India",
                "date_of_birth": "2000-05-15",
                "role": "USER",
                "is_verified": True,
                "registration_complete": True,
                "is_profile_completed": True,
                "profile_completed": True,
            })

        comp_res = await competition_collection.insert_one({
            "title": f"Unvote Test Comp {uid}",
            "description": "Test toggle and unvote",
            "category": "art",
            "start_date": (now - timedelta(days=1)).isoformat(),
            "end_date": (now + timedelta(days=5)).isoformat(),
            "is_published": True,
            "audience_voting_enabled": True,
            "judge_scoring_enabled": False,
            "voting_status": "OPEN",
            "submissions_published": True,
            "allow_image_upload": True,
            "current_round": 1,
            "created_at": now,
        })
        comp_id = str(comp_res.inserted_id)

        sub_res = await competition_submission_collection.insert_one({
            "competition_id": comp_id,
            "user_email": artist_email,
            "user_name": "Artist Unvote",
            "category": "art",
            "title": "Sunset Study",
            "status": "APPROVED",
            "is_published_for_voting": True,
            "files": {"image_file": "https://res.cloudinary.com/demo/image/upload/sample.jpg"},
            "submitted_at": now,
        })
        sub_id = str(sub_res.inserted_id)

        voter_headers = {"Authorization": f"Bearer {create_access_token({'sub': voter_email, 'type': 'user'})}"}
        paid_headers = {"Authorization": f"Bearer {create_access_token({'sub': paid_voter_email, 'type': 'user'})}"}

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # 1. Standard POST vote works (backwards compatible)
            r1 = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub_id, "source": "WEBSITE"},
                headers=voter_headers,
            )
            assert r1.status_code == 200, r1.text
            d1 = r1.json()
            assert d1["action"] == "voted"
            assert d1["voted"] is True
            assert d1["has_voted"] is True
            assert d1["audience_votes"] == 1

            # 2. Duplicate POST without toggle still returns 400 (mobile safe)
            r_dup = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub_id, "source": "MOBILE_APP"},
                headers=voter_headers,
            )
            assert r_dup.status_code == 400, r_dup.text

            # 3. my-votes reports voted IDs and can_unvote=True
            r_my = await ac.get(f"/api/v1/competitions/{comp_id}/my-votes", headers=voter_headers)
            assert r_my.status_code == 200, r_my.text
            my = r_my.json()
            assert my["can_vote"] is True
            assert my["can_unvote"] is True
            assert sub_id in my["voted_ids"]
            assert artist_email in my["voted_ids"]

            # 4. Gallery reports has_voted=True & can_unvote=True
            r_gal = await ac.get(f"/api/v1/competitions/{comp_id}/submissions-gallery", headers=voter_headers)
            # Route alias check (/gallery)
            if r_gal.status_code == 404:
                r_gal = await ac.get(f"/api/v1/competitions/{comp_id}/gallery", headers=voter_headers)
            assert r_gal.status_code == 200, r_gal.text
            gal = r_gal.json()
            assert gal["can_unvote"] is True
            assert gal["submissions"][0]["has_voted"] is True
            assert gal["submissions"][0]["can_unvote"] is True

            # 5. POST with toggle=True removes the vote (Facebook-style unlike)
            r_tog_off = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub_id, "source": "WEBSITE", "toggle": True},
                headers=voter_headers,
            )
            assert r_tog_off.status_code == 200, r_tog_off.text
            d_off = r_tog_off.json()
            assert d_off["action"] == "unvoted"
            assert d_off["voted"] is False
            assert d_off["has_voted"] is False
            assert d_off["audience_votes"] == 0

            # 6. my-votes is now empty
            r_my2 = await ac.get(f"/api/v1/competitions/{comp_id}/my-votes", headers=voter_headers)
            assert r_my2.status_code == 200, r_my2.text
            assert r_my2.json()["voted_ids"] == []

            # 7. Re-vote using toggle=True adds the vote back
            r_tog_on = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub_id, "source": "WEBSITE", "toggle": True},
                headers=voter_headers,
            )
            assert r_tog_on.status_code == 200, r_tog_on.text
            assert r_tog_on.json()["action"] == "voted"
            assert r_tog_on.json()["audience_votes"] == 1

            # 8. DELETE removes the vote cleanly
            r_del = await ac.delete(
                f"/api/v1/competitions/{comp_id}/vote",
                params={"participant_id": sub_id},
                headers=voter_headers,
            )
            assert r_del.status_code == 200, r_del.text
            assert r_del.json()["action"] == "unvoted"
            assert r_del.json()["audience_votes"] == 0

            # 9. Deleting again returns 404
            r_del_404 = await ac.delete(
                f"/api/v1/competitions/{comp_id}/vote",
                params={"participant_id": sub_id},
                headers=voter_headers,
            )
            assert r_del_404.status_code == 404, r_del_404.text

            # 10. Paid vote packs cannot be unvoted
            r_paid = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={
                    "participant_id": sub_id,
                    "source": "WEBSITE",
                    "is_paid_pack": True,
                    "payment_reference": f"pay_test_{uid}",
                },
                headers=paid_headers,
            )
            assert r_paid.status_code == 200, r_paid.text
            r_paid_del = await ac.delete(
                f"/api/v1/competitions/{comp_id}/vote",
                params={"participant_id": sub_id},
                headers=paid_headers,
            )
            assert r_paid_del.status_code == 400, r_paid_del.text
            assert "paid" in r_paid_del.json()["detail"].lower()

            # 11. Closing voting blocks unvote & toggle
            await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub_id, "source": "WEBSITE"},
                headers=voter_headers,
            )
            await competition_collection.update_one(
                {"_id": ObjectId(comp_id)},
                {"$set": {"voting_status": "CLOSED"}},
            )
            r_closed_del = await ac.delete(
                f"/api/v1/competitions/{comp_id}/vote",
                params={"participant_id": sub_id},
                headers=voter_headers,
            )
            assert r_closed_del.status_code == 400, r_closed_del.text
            r_closed_tog = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub_id, "source": "WEBSITE", "toggle": True},
                headers=voter_headers,
            )
            assert r_closed_tog.status_code == 400, r_closed_tog.text
    finally:
        if comp_id:
            await audience_vote_collection.delete_many({"competition_id": comp_id})
            await competition_submission_collection.delete_many({"competition_id": comp_id})
            if ObjectId.is_valid(comp_id):
                await competition_collection.delete_one({"_id": ObjectId(comp_id)})
        await user_collection.delete_many({"email": {"$in": [artist_email, voter_email, paid_voter_email]}})
