from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from bson import ObjectId
from httpx import ASGITransport, AsyncClient

from app.core.database import (
    admin_collection,
    audience_vote_collection,
    competition_collection,
    competition_registration_collection,
    competition_submission_collection,
    user_collection,
)
from app.core.security import create_access_token
from app.main import app

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\x0bIDATx\x9cc`\x00\x00\x00"
    b"\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.mark.asyncio
async def test_competition_post_deadline_all_publish_voting_days_window_and_cloudinary_media_delete_e2e():
    """
    End-to-End Test:
    1. Admin creates competition with start/end dates, registration_deadline, and `voting_time: 3` (3 days voting after publish).
    2. Participants register and upload pictures.
    3. Admin views participants & uploaded pictures (`can_publish_submissions` is False before registration_deadline).
    4. Attempting to Publish All OR single publish BEFORE registration_deadline fails with 400.
    5. Registration deadline passes -> Admin clicks Publish All -> all participants' pictures publish together,
       and voting window opens for exactly 3 days from publish timestamp (`voting_starts_at` -> `voting_ends_at`).
    6. Normal user views gallery & votes successfully during the 3-day window.
    7. After the 3-day voting window expires -> voting endpoints reject votes cleanly & public gallery shows `can_vote=False`, `voting_status=ENDED`.
    8. Admin deletes uploaded media (single + bulk) -> deletes ONLY Cloudinary assets (`delete_cloudinary_asset_by_url`),
       clears media URLs in DB to free storage, while keeping participant registrations & votes intact.
    """
    uid = str(ObjectId())[:8]
    admin_email = f"admin_win_{uid}@upgradetalentsindia.in"
    part1_email = f"part1_win_{uid}@example.com"
    part2_email = f"part2_win_{uid}@example.com"
    voter1_email = f"voter1_win_{uid}@example.com"
    voter2_email = f"voter2_win_{uid}@example.com"
    comp_id = None

    all_users = [part1_email, part2_email, voter1_email, voter2_email]

    try:
        await admin_collection.insert_one({"email": admin_email, "name": "Window Admin", "role": "super_admin"})
        for idx, em in enumerate(all_users):
            await user_collection.insert_one({
                "email": em,
                "name": f"User {idx+1}",
                "full_name": f"Participant {idx+1}" if idx < 2 else f"Voter {idx-1}",
                "phone_number": f"987000001{idx}",
                "parent_phone_number": f"987000002{idx}",
                "address": "Kolkata, India",
                "date_of_birth": "2000-01-10",
                "role": "USER",
                "is_verified": True,
                "registration_complete": True,
                "is_profile_completed": True,
                "profile_completed": True,
            })

        admin_headers = {"Authorization": f"Bearer {create_access_token({'sub': admin_email, 'type': 'admin', 'role': 'super_admin'})}"}
        p1_headers = {"Authorization": f"Bearer {create_access_token({'sub': part1_email, 'type': 'user'})}"}
        p2_headers = {"Authorization": f"Bearer {create_access_token({'sub': part2_email, 'type': 'user'})}"}
        v1_headers = {"Authorization": f"Bearer {create_access_token({'sub': voter1_email, 'type': 'user'})}"}
        v2_headers = {"Authorization": f"Bearer {create_access_token({'sub': voter2_email, 'type': 'user'})}"}

        now = datetime.now(timezone.utc)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # 1. Create competition (Jan 1 - Jan 15 style, with voting_time = 3 days)
            comp_payload = {
                "title": f"Art Festival Voting Window {uid}",
                "description": "3-day voting after publish, publish only after registration deadline.",
                "category": "Painting",
                "start_date": (now - timedelta(days=1)).isoformat(),
                "end_date": (now + timedelta(days=14)).isoformat(),
                "registration_start_date": (now - timedelta(days=2)).isoformat(),
                "registration_deadline": (now + timedelta(days=3)).isoformat(),
                "submission_deadline": (now + timedelta(days=6)).isoformat(),
                "participation_fee": 0.0,
                "is_published": True,
                "audience_voting_enabled": True,
                "judge_scoring_enabled": False,
                "audience_vote_weight": 100.0,
                "judge_score_weight": 0.0,
                "voting_time": 3,
                "allow_image_upload": True,
                "submission_formats": ["IMAGE"],
            }
            r_create = await ac.post("/api/admin/advanced-competitions/", json=comp_payload, headers=admin_headers)
            assert r_create.status_code == 200, f"Create failed: {r_create.text}"
            comp_data = r_create.json()
            comp_id = comp_data["_id"]
            assert comp_data["voting_duration_days"] == 3.0
            assert comp_data["voting_time"] == 3.0

            # 2. Both participants register & upload their artwork pictures
            for hdrs in (p1_headers, p2_headers):
                r_reg = await ac.post(
                    f"/api/v1/competitions/{comp_id}/register",
                    json={"rules_accepted": True},
                    headers=hdrs,
                )
                assert r_reg.status_code == 200, r_reg.text

            cloud_url_1 = f"https://res.cloudinary.com/mkbilzxz/image/upload/v1700000001/eventora/submissions/pic1_{uid}.png"
            cloud_url_2 = f"https://res.cloudinary.com/mkbilzxz/image/upload/v1700000002/eventora/submissions/pic2_{uid}.png"

            with patch("app.api.routes.advanced_competitions.upload_image", side_effect=[cloud_url_1, cloud_url_2]):
                r_s1 = await ac.post(
                    f"/api/v1/competitions/{comp_id}/submissions",
                    headers=p1_headers,
                    data={"field_names": "artwork_image", "title": "Artwork 1"},
                    files=[("files", ("art1.png", TINY_PNG, "image/png"))],
                )
                assert r_s1.status_code == 200, r_s1.text
                sub1_id = r_s1.json()["submission_id"]

                r_s2 = await ac.post(
                    f"/api/v1/competitions/{comp_id}/submissions",
                    headers=p2_headers,
                    data={"field_names": "artwork_image", "title": "Artwork 2"},
                    files=[("files", ("art2.png", TINY_PNG, "image/png"))],
                )
                assert r_s2.status_code == 200, r_s2.text
                sub2_id = r_s2.json()["submission_id"]

            # 3. Admin inspects participants & submissions -> sees uploaded pictures, and cannot publish before registration deadline
            r_parts = await ac.get(f"/api/admin/advanced-competitions/{comp_id}/participants", headers=admin_headers)
            assert r_parts.status_code == 200, r_parts.text
            parts_json = r_parts.json()
            assert parts_json["can_publish_submissions"] is False
            assert {p["artwork_url"] for p in parts_json["participants"]} == {cloud_url_1, cloud_url_2}

            r_subs = await ac.get(f"/api/admin/advanced-competitions/{comp_id}/submissions", headers=admin_headers)
            assert r_subs.status_code == 200, r_subs.text
            subs_json = r_subs.json()
            assert subs_json["can_publish_submissions"] is False
            assert subs_json["publish_blocked_reason"] is not None

            # 4. Publishing BEFORE registration_deadline MUST fail (both All Publish & single publish)
            r_early_pub = await ac.post(
                f"/api/admin/advanced-competitions/{comp_id}/submissions/publish",
                json={"open_voting": True, "publish_competition": True},
                headers=admin_headers,
            )
            assert r_early_pub.status_code == 400
            assert "registration deadline" in r_early_pub.json()["detail"].lower()

            r_early_single = await ac.post(
                f"/api/admin/advanced-competitions/{comp_id}/submissions/{sub1_id}/publish",
                headers=admin_headers,
            )
            assert r_early_single.status_code == 400
            assert "registration deadline" in r_early_single.json()["detail"].lower()

            # 5. Simulate registration deadline passing -> Admin clicks Publish All
            await competition_collection.update_one(
                {"_id": ObjectId(comp_id)},
                {"$set": {"registration_deadline": (now - timedelta(minutes=10)).isoformat()}},
            )

            r_all_pub = await ac.post(
                f"/api/admin/advanced-competitions/{comp_id}/submissions/publish",
                json={"open_voting": True, "publish_competition": True},
                headers=admin_headers,
            )
            assert r_all_pub.status_code == 200, r_all_pub.text
            pub_body = r_all_pub.json()
            assert pub_body["total_published_submissions"] == 2
            assert pub_body["voting_duration_days"] == 3.0
            assert pub_body["voting_starts_at"] is not None
            assert pub_body["voting_ends_at"] is not None

            v_start = datetime.fromisoformat(pub_body["voting_starts_at"])
            v_end = datetime.fromisoformat(pub_body["voting_ends_at"])
            assert 2.99 <= (v_end - v_start).total_seconds() / 86400 <= 3.01

            # 6. During the 3-day window, normal users see gallery & cast vote
            r_gal_open = await ac.get(f"/api/v1/competitions/{comp_id}/submissions", headers=v1_headers)
            assert r_gal_open.status_code == 200
            assert r_gal_open.json()["can_vote"] is True
            assert r_gal_open.json()["can_user_vote"] is True
            assert r_gal_open.json()["voting_status"] == "OPEN"
            assert r_gal_open.json()["voting_duration_days"] == 3.0

            r_vote_ok = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub1_id, "source": "WEBSITE"},
                headers=v1_headers,
            )
            assert r_vote_ok.status_code == 200, r_vote_ok.text

            # 7. Simulate 3 days + 5 minutes passing after publish -> voting window closes automatically
            expired_start = datetime.now(timezone.utc) - timedelta(days=3, minutes=5)
            expired_end = expired_start + timedelta(days=3)
            await competition_collection.update_one(
                {"_id": ObjectId(comp_id)},
                {"$set": {
                    "submissions_published_at": expired_start,
                    "voting_starts_at": expired_start,
                    "voting_ends_at": expired_end,
                    "voting_deadline": expired_end,
                }},
            )
            from app.core.cache import FastCache
            FastCache.delete(f"pub_gallery_{comp_id}")
            FastCache.delete(f"act_comp_{comp_id}")

            r_gal_closed = await ac.get(f"/api/v1/competitions/{comp_id}/submissions", headers=v2_headers)
            assert r_gal_closed.status_code == 200
            assert r_gal_closed.json()["can_vote"] is False
            assert r_gal_closed.json()["can_user_vote"] is False
            assert r_gal_closed.json()["voting_status"] == "ENDED"

            r_vote_late = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub2_id, "source": "WEBSITE"},
                headers=v2_headers,
            )
            assert r_vote_late.status_code == 400
            assert "ended" in r_vote_late.json()["detail"].lower()

            # 8. Admin deletes uploaded pictures from Cloudinary storage (single, then bulk all)
            deleted_urls = []

            def _mock_delete_cloudinary(url: str) -> bool:
                deleted_urls.append(url)
                return True

            with patch("app.api.routes.admin_competitions.delete_cloudinary_asset_by_url", side_effect=_mock_delete_cloudinary):
                r_del_one = await ac.delete(
                    f"/api/admin/advanced-competitions/{comp_id}/submissions/{sub1_id}/media",
                    headers=admin_headers,
                )
                assert r_del_one.status_code == 200, r_del_one.text
                assert r_del_one.json()["deleted_cloudinary_assets"] == 1
                assert cloud_url_1 in deleted_urls
                assert cloud_url_2 not in deleted_urls

                r_del_all = await ac.delete(
                    f"/api/admin/advanced-competitions/{comp_id}/submissions/media",
                    headers=admin_headers,
                )
                assert r_del_all.status_code == 200, r_del_all.text
                assert r_del_all.json()["deleted_cloudinary_assets"] == 1
                assert cloud_url_2 in deleted_urls

            # Verify DB submission media cleared to free storage, while registration & votes remain intact
            s1_doc = await competition_submission_collection.find_one({"_id": ObjectId(sub1_id)})
            s2_doc = await competition_submission_collection.find_one({"_id": ObjectId(sub2_id)})
            assert s1_doc["media_deleted"] is True and s1_doc["artwork_url"] is None and s1_doc["files"] == {}
            assert s2_doc["media_deleted"] is True and s2_doc["artwork_url"] is None and s2_doc["files"] == {}

            reg_cnt = await competition_registration_collection.count_documents({"competition_id": str(comp_id)})
            vote_cnt = await audience_vote_collection.count_documents({"competition_id": str(comp_id)})
            assert reg_cnt == 2
            assert vote_cnt == 1
    finally:
        if comp_id and ObjectId.is_valid(str(comp_id)):
            await competition_collection.delete_one({"_id": ObjectId(str(comp_id))})
            await competition_registration_collection.delete_many({"competition_id": {"$in": [str(comp_id), ObjectId(str(comp_id))]}})
            await competition_submission_collection.delete_many({"competition_id": {"$in": [str(comp_id), ObjectId(str(comp_id))]}})
            await audience_vote_collection.delete_many({"competition_id": {"$in": [str(comp_id), ObjectId(str(comp_id))]}})
        await user_collection.delete_many({"email": {"$in": all_users}})
        await admin_collection.delete_many({"email": admin_email})
