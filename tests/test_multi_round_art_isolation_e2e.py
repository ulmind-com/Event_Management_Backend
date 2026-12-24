import pytest
from datetime import datetime, timezone, timedelta
from bson import ObjectId
from unittest.mock import patch
from httpx import AsyncClient, ASGITransport

from app.main import app
from app.core.database import (
    competition_collection,
    competition_registration_collection,
    competition_submission_collection,
    audience_vote_collection,
    user_collection,
    admin_collection,
)
from app.core.security import create_access_token

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\x0bIDATx\x9cc`\x00\x00\x00"
    b"\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.mark.asyncio
async def test_multi_round_art_submissions_gallery_and_voting_isolation_e2e():
    """
    Reproduces exact client scenario:
    - 4 artists enter Round 1 and upload Round 1 artworks.
    - Public votes in Round 1.
    - Admin advances Top 2 to Round 2 (2 eliminated).
    - Round 2 gallery MUST be empty (no Round 1 photos from eliminated OR qualified artists).
    - Round 1 gallery STILL shows all 4 Round 1 photos & votes (read-only).
    - Eliminated artist CANNOT submit in Round 2 (403).
    - Qualified artist sees has_submitted=False for Round 2 & uploads a NEW Round 2 photo (Round 1 preserved).
    - Round 2 gallery shows ONLY the new Round 2 photo with 0 votes.
    - Round 2 leaderboard does NOT leak Round 1 artwork_url into Round 2.
    - Voting on Round 1 submission or eliminated artist during Round 2 is rejected (400).
    - Voting on new Round 2 submission succeeds (200) with fresh vote count = 1.
    - Admin gallery filters strictly by round_number=1 vs round_number=2.
    """
    uid = str(ObjectId())[:8]
    admin_email = f"admin_mr_{uid}@upgradetalentsindia.in"
    artists = [f"mr_artist{i}_{uid}@example.com" for i in range(1, 5)]
    voter1 = f"mr_voter1_{uid}@example.com"
    voter2 = f"mr_voter2_{uid}@example.com"
    comp_id = None
    now = datetime.now(timezone.utc)

    try:
        await admin_collection.insert_one({"email": admin_email, "name": "MR Admin", "role": "super_admin"})
        for idx, em in enumerate(artists + [voter1, voter2]):
            await user_collection.insert_one({
                "email": em,
                "name": f"User {idx+1}",
                "full_name": f"Artist {idx+1}" if idx < 4 else f"Voter {idx-3}",
                "phone_number": f"987657700{idx}",
                "parent_phone_number": f"987656600{idx}",
                "address": "Kolkata, India",
                "date_of_birth": "2000-05-15",
                "role": "USER",
                "is_verified": True,
                "registration_complete": True,
                "is_profile_completed": True,
                "profile_completed": True,
            })

        admin_h = {"Authorization": f"Bearer {create_access_token({'sub': admin_email, 'type': 'admin', 'role': 'super_admin'})}"}
        artist_h = [{"Authorization": f"Bearer {create_access_token({'sub': em, 'type': 'user'})}"} for em in artists]
        v1_h = {"Authorization": f"Bearer {create_access_token({'sub': voter1, 'type': 'user'})}"}
        v2_h = {"Authorization": f"Bearer {create_access_token({'sub': voter2, 'type': 'user'})}"}

        comp_res = await competition_collection.insert_one({
            "title": f"Multi Round Art {uid}",
            "description": "Two round art competition",
            "category": "art",
            "start_date": (now - timedelta(days=2)).isoformat(),
            "end_date": (now + timedelta(days=10)).isoformat(),
            "is_published": True,
            "audience_voting_enabled": True,
            "judge_scoring_enabled": False,
            "voting_status": "OPEN",
            "submissions_published": True,
            "allow_image_upload": True,
            "submission_formats": ["IMAGE"],
            "dynamic_submission_fields": [{"name": "artwork_image", "label": "Artwork", "type": "IMAGE", "required": True}],
            "current_round": 1,
            "total_rounds": 2,
            "rounds": [
                {"round_number": 1, "name": "Round 1", "status": "ACTIVE", "advancing_count": 2, "is_final_round": False},
                {"round_number": 2, "name": "Round 2 - Finale", "status": "UPCOMING", "advancing_count": None, "is_final_round": True},
            ],
            "created_at": now,
        })
        comp_id = str(comp_res.inserted_id)

        r1_sub_ids = []
        for idx, em in enumerate(artists):
            await competition_registration_collection.insert_one({
                "competition_id": comp_id,
                "user_email": em,
                "user_name": f"Artist {idx+1}",
                "category": "Senior",
                "status": "CONFIRMED",
                "payment_status": "NOT_REQUIRED",
                "is_confirmed": True,
                "qualified_rounds": [1],
                "current_round": 1,
                "highest_round": 1,
                "round_status": "QUALIFIED",
                "registered_at": now,
            })
            # Intentionally omit round_number on Artist 1 to verify legacy Round 1 docs work!
            sub_doc = {
                "competition_id": comp_id,
                "user_email": em,
                "user_name": f"Artist {idx+1}",
                "category": "Senior",
                "title": f"R1 Art {idx+1}",
                "status": "APPROVED",
                "is_published_for_voting": True,
                "files": {"artwork_image": f"https://res.cloudinary.com/demo/image/upload/r1_{idx+1}.png"},
                "artwork_url": f"https://res.cloudinary.com/demo/image/upload/r1_{idx+1}.png",
                "primary_image_url": f"https://res.cloudinary.com/demo/image/upload/r1_{idx+1}.png",
                "submitted_at": now,
            }
            if idx > 0:
                sub_doc["round_number"] = 1
            s_res = await competition_submission_collection.insert_one(sub_doc)
            r1_sub_ids.append(str(s_res.inserted_id))

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # Round 1 votes: Artist 1 gets 2 votes, Artist 2 gets 1 vote, Artist 3 & 4 get 0 votes
            await ac.post(f"/api/v1/competitions/{comp_id}/vote", json={"participant_id": r1_sub_ids[0], "round_number": 1}, headers=v1_h)
            await ac.post(f"/api/v1/competitions/{comp_id}/vote", json={"participant_id": r1_sub_ids[0], "round_number": 1}, headers=v2_h)
            await ac.post(f"/api/v1/competitions/{comp_id}/vote", json={"participant_id": r1_sub_ids[1], "round_number": 1}, headers=v1_h)

            # Advance Top 2 (Artist 1 & Artist 2) to Round 2
            r_adv = await ac.post(
                f"/api/admin/advanced-competitions/{comp_id}/rounds/1/advance",
                json={"contestant_ids": [artists[0], artists[1]], "next_round_number": 2},
                headers=admin_h,
            )
            assert r_adv.status_code == 200, r_adv.text

            # 1. Default gallery (Round 2) MUST be empty (0 Round 1 photos leaked!)
            g2 = await ac.get(f"/api/v1/competitions/{comp_id}/gallery", headers=v1_h)
            assert g2.status_code == 200, g2.text
            g2d = g2.json()
            assert g2d["round_number"] == 2
            assert g2d["current_round"] == 2
            assert g2d["total_rounds"] == 2
            assert g2d["total_submissions"] == 0, f"Round 1 photos leaked into Round 2: {g2d['submissions']}"
            assert g2d["qualified_contestant_count"] == 2

            # 2. Round 1 gallery still shows all 4 Round 1 entries & votes (read-only)
            g1 = await ac.get(f"/api/v1/competitions/{comp_id}/gallery", params={"round_number": 1}, headers=v1_h)
            assert g1.status_code == 200, g1.text
            g1d = g1.json()
            assert g1d["total_submissions"] == 4
            assert g1d["can_vote"] is False

            # 3. Eliminated artist (Artist 3) sees NOT qualified & gets 403 on upload
            reg3 = await ac.get(f"/api/v1/competitions/{comp_id}/my-registration", headers=artist_h[2])
            assert reg3.status_code == 200, reg3.text
            assert reg3.json()["is_qualified_for_current_round"] is False
            assert reg3.json()["can_submit"] is False
            with patch("app.api.routes.advanced_competitions.upload_image", return_value="https://res.cloudinary.com/demo/image/upload/bad.png"):
                bad_up = await ac.post(
                    f"/api/v1/competitions/{comp_id}/submissions",
                    files=[("files", ("bad.png", TINY_PNG, "image/png"))],
                    data={"field_names": '["artwork_image"]', "title": "Should Fail"},
                    headers=artist_h[2],
                )
            assert bad_up.status_code == 403, bad_up.text

            # 4. Qualified artist (Artist 1) sees fresh Round 2 upload state (has_submitted=False)
            reg1 = await ac.get(f"/api/v1/competitions/{comp_id}/my-registration", headers=artist_h[0])
            assert reg1.status_code == 200, reg1.text
            assert reg1.json()["is_qualified_for_current_round"] is True
            assert reg1.json()["has_submitted"] is False
            assert reg1.json()["can_submit"] is True

            # 5. Qualified artist uploads brand-new Round 2 photo
            with patch("app.api.routes.advanced_competitions.upload_image", return_value="https://res.cloudinary.com/demo/image/upload/r2_artist1.png"):
                up1 = await ac.post(
                    f"/api/v1/competitions/{comp_id}/submissions",
                    files=[("files", ("r2_art1.png", TINY_PNG, "image/png"))],
                    data={"field_names": '["artwork_image"]', "title": "R2 Masterpiece 1"},
                    headers=artist_h[0],
                )
            assert up1.status_code == 200, up1.text
            r2_sub1_id = up1.json()["submission_id"]
            assert r2_sub1_id != r1_sub_ids[0], "Round 2 upload must create a NEW submission document and preserve Round 1!"

            # Round 1 submission still intact!
            old_sub = await competition_submission_collection.find_one({"_id": ObjectId(r1_sub_ids[0])})
            assert old_sub is not None and old_sub["title"] == "R1 Art 1"

            # 6. Round 2 gallery shows ONLY Artist 1's new Round 2 photo with 0 votes!
            g2_after = await ac.get(f"/api/v1/competitions/{comp_id}/gallery", headers=v1_h)
            assert g2_after.status_code == 200, g2_after.text
            g2_items = g2_after.json()["submissions"]
            assert len(g2_items) == 1
            assert g2_items[0]["submission_id"] == r2_sub1_id
            assert g2_items[0]["round_number"] == 2
            assert g2_items[0]["audience_votes"] == 0

            # 7. Round 2 leaderboard shows Artist 2 with EMPTY artwork_url (not Round 1 photo!)
            lb2 = await ac.get(f"/api/admin/advanced-competitions/{comp_id}/rounds/2/leaderboard", headers=admin_h)
            assert lb2.status_code == 200, lb2.text
            lb2_rows = {row["email"]: row for row in lb2.json()["leaderboard"]}
            assert set(lb2_rows.keys()) == {artists[0], artists[1]}
            assert lb2_rows[artists[0]]["submission_id"] == r2_sub1_id
            assert lb2_rows[artists[1]]["submission_id"] is None
            assert lb2_rows[artists[1]]["artwork_url"] == ""

            # 7b. Round 1 leaderboard accurately marks ONLY Artist 1 & 2 as advancing (not eliminated 3 & 4)
            lb1 = await ac.get(f"/api/admin/advanced-competitions/{comp_id}/rounds/1/leaderboard", headers=admin_h)
            assert lb1.status_code == 200, lb1.text
            lb1_rows = {row["email"]: row for row in lb1.json()["leaderboard"]}
            assert lb1_rows[artists[0]]["is_advancing"] is True
            assert lb1_rows[artists[1]]["is_advancing"] is True
            assert lb1_rows[artists[2]]["is_advancing"] is False
            assert lb1_rows[artists[3]]["is_advancing"] is False
            assert lb1_rows[artists[2]]["round_status"] == "ELIMINATED"
            assert lb1_rows[artists[3]]["round_status"] == "ELIMINATED"
            assert lb1_rows[artists[0]]["vote_count"] == 2
            assert lb1_rows[artists[1]]["vote_count"] == 1

            # 8. Voting on Round 1 submission OR eliminated artist in Round 2 is blocked (400)
            v_r1_in_r2 = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": r1_sub_ids[0], "round_number": 2},
                headers=v1_h,
            )
            assert v_r1_in_r2.status_code == 400, v_r1_in_r2.text
            v_elim_in_r2 = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": artists[2], "round_number": 2},
                headers=v1_h,
            )
            assert v_elim_in_r2.status_code == 400, v_elim_in_r2.text

            # 9. Voting on new Round 2 submission succeeds with fresh vote count = 1
            v_r2_ok = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": r2_sub1_id, "round_number": 2},
                headers=v1_h,
            )
            assert v_r2_ok.status_code == 200, v_r2_ok.text
            assert v_r2_ok.json()["audience_votes"] == 1

            # 10. Admin gallery round filters return exact round sets
            adm_r1 = await ac.get(f"/api/admin/advanced-competitions/{comp_id}/submissions", params={"round_number": 1}, headers=admin_h)
            adm_r2 = await ac.get(f"/api/admin/advanced-competitions/{comp_id}/submissions", params={"round_number": 2}, headers=admin_h)
            assert adm_r1.status_code == 200 and len(adm_r1.json()["submissions"]) == 4
            assert adm_r2.status_code == 200 and len(adm_r2.json()["submissions"]) == 1
            assert adm_r2.json()["submissions"][0]["submission_id"] == r2_sub1_id
            assert adm_r2.json()["submissions"][0]["audience_votes"] == 1
    finally:
        if comp_id:
            await audience_vote_collection.delete_many({"competition_id": comp_id})
            await competition_submission_collection.delete_many({"competition_id": comp_id})
            await competition_registration_collection.delete_many({"competition_id": comp_id})
            if ObjectId.is_valid(comp_id):
                await competition_collection.delete_one({"_id": ObjectId(comp_id)})
        await user_collection.delete_many({"email": {"$in": artists + [voter1, voter2]}})
        await admin_collection.delete_many({"email": admin_email})
