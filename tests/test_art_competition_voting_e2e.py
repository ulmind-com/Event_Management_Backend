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
    leaderboard_result_collection,
    user_collection,
    admin_collection,
    db,
)
from app.core.security import create_access_token


# Valid 1x1 transparent PNG bytes
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\x0bIDATx\x9cc`\x00\x00\x00"
    b"\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.mark.asyncio
async def test_art_competition_end_to_end_publish_gallery_and_vote_only_selection():
    """
    End-to-End Test:
    1. Admin creates an Art competition with entry fee, Judging OFF, Audience Voting ON, Image upload enabled.
    2. Participants pay entry fee & register, then upload their Art pictures & submit.
    3. Admin checks participants & submissions dashboard: sees participant count & uploaded pictures.
    4. Before Admin publishes submissions: normal website users CANNOT see submissions or vote.
    5. Admin publishes submissions for public viewing & voting.
    6. Normal website users view submitted Art pictures in public gallery & cast votes (voters vs participants rules enforced).
    7. Admin finalizes & publishes winners strictly based on Votes (Judging OFF) -> both step-by-step lifecycle and finalize-by-votes work cleanly.
    """
    uid = str(ObjectId())[:8]
    admin_email = f"admin_art_{uid}@upgradetalentsindia.in"
    artist1_email = f"artist1_{uid}@example.com"
    artist2_email = f"artist2_{uid}@example.com"
    voter1_email = f"voter1_{uid}@example.com"
    voter2_email = f"voter2_{uid}@example.com"
    voter3_email = f"voter3_{uid}@example.com"

    all_users = [artist1_email, artist2_email, voter1_email, voter2_email, voter3_email]
    comp_id = None

    try:
        # Setup Admin & Users
        await admin_collection.insert_one({
            "email": admin_email,
            "name": "Art Admin",
            "role": "super_admin",
        })
        for idx, em in enumerate(all_users):
            await user_collection.insert_one({
                "email": em,
                "name": f"User {idx+1}",
                "full_name": f"Artist One" if em == artist1_email else (f"Artist Two" if em == artist2_email else f"Voter {idx}"),
                "phone_number": f"987650000{idx}",
                "parent_phone_number": f"987651111{idx}",
                "address": "Kolkata, India",
                "date_of_birth": "2000-05-15",
                "role": "USER",
                "is_verified": True,
                "registration_complete": True,
                "is_profile_completed": True,
                "profile_completed": True,
            })

        admin_headers = {"Authorization": f"Bearer {create_access_token({'sub': admin_email, 'type': 'admin', 'role': 'super_admin'})}"}
        a1_headers = {"Authorization": f"Bearer {create_access_token({'sub': artist1_email, 'type': 'user'})}"}
        a2_headers = {"Authorization": f"Bearer {create_access_token({'sub': artist2_email, 'type': 'user'})}"}
        v1_headers = {"Authorization": f"Bearer {create_access_token({'sub': voter1_email, 'type': 'user'})}"}
        v2_headers = {"Authorization": f"Bearer {create_access_token({'sub': voter2_email, 'type': 'user'})}"}
        v3_headers = {"Authorization": f"Bearer {create_access_token({'sub': voter3_email, 'type': 'user'})}"}

        now = datetime.now(timezone.utc)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:

            # ── 1. Admin creates Art Competition (Judging OFF, Voting ON, Image Upload, Entry Fee ₹199) ──
            comp_payload = {
                "title": f"National Art Contest {uid}",
                "description": "Upload your best artwork and win by public votes!",
                "category": "Painting",
                "categories": [
                    {"name": "Painting", "price": 199.0},
                    {"name": "Digital Art", "price": 299.0},
                ],
                "start_date": (now - timedelta(days=1)).isoformat(),
                "end_date": (now + timedelta(days=10)).isoformat(),
                "registration_start_date": (now - timedelta(days=2)).isoformat(),
                "registration_deadline": (now + timedelta(days=5)).isoformat(),
                "submission_deadline": (now + timedelta(days=7)).isoformat(),
                "participation_fee": 199.0,
                "currency": "INR",
                "is_published": True,
                "audience_voting_enabled": True,
                "judge_scoring_enabled": False,  # JUDGING IS OFF!
                "audience_vote_weight": 100.0,
                "judge_score_weight": 0.0,
                "allow_image_upload": True,
                "submission_formats": ["IMAGE"],
            }
            r_create = await ac.post("/api/admin/advanced-competitions/", json=comp_payload, headers=admin_headers)
            assert r_create.status_code == 200, f"Create comp failed: {r_create.text}"
            comp_data = r_create.json()
            comp_id = comp_data["_id"]
            assert comp_data["judge_scoring_enabled"] is False
            assert comp_data["judging_status"] == "CLOSED"
            assert comp_data["audience_voting_enabled"] is True
            assert comp_data["voting_status"] == "OPEN"
            assert comp_data["submissions_published"] is False

            # ── 2. Participants register with entry fee & confirm payment ──
            with patch(
                "app.services.payment.PaymentService.initiate_payment",
                return_value={"order_id": f"order_test_{uid}", "amount": 19900, "currency": "INR", "key_id": "rzp_test"},
            ):
                r_reg1 = await ac.post(
                    f"/api/v1/competitions/{comp_id}/register",
                    json={"rules_accepted": True, "payment_method": "ONLINE", "category": "Painting"},
                    headers=a1_headers,
                )
                assert r_reg1.status_code == 200, f"Artist 1 reg failed: {r_reg1.text}"
                assert r_reg1.json()["status"] == "PENDING"
                ref1 = r_reg1.json()["reference"]

                r_reg2 = await ac.post(
                    f"/api/v1/competitions/{comp_id}/register",
                    json={"rules_accepted": True, "payment_method": "ONLINE", "category": "Painting"},
                    headers=a2_headers,
                )
                assert r_reg2.status_code == 200, f"Artist 2 reg failed: {r_reg2.text}"
                ref2 = r_reg2.json()["reference"]

            # Unpaid participant CANNOT submit artwork yet
            r_unpaid_sub = await ac.post(
                f"/api/v1/competitions/{comp_id}/submissions",
                headers=a1_headers,
                data={"field_names": "artwork_image", "title": "Early Upload"},
                files=[("files", ("art1.png", TINY_PNG, "image/png"))],
            )
            assert r_unpaid_sub.status_code == 403

            # Confirm entry fee payments (simulating verified Razorpay payment)
            await competition_registration_collection.update_one(
                {"registration_reference": ref1},
                {"$set": {"status": "CONFIRMED", "payment_status": "PAID", "payment_status_display": "SUCCESS"}},
            )
            await competition_registration_collection.update_one(
                {"registration_reference": ref2},
                {"$set": {"status": "CONFIRMED", "payment_status": "PAID", "payment_status_display": "SUCCESS"}},
            )

            # ── 3. Confirmed participants upload Art Pictures & Submit ──
            # Non-image executable file (.exe) should be rejected on IMAGE competition
            r_bad_file = await ac.post(
                f"/api/v1/competitions/{comp_id}/submissions",
                headers=a1_headers,
                data={"field_names": "artwork_image", "title": "Invalid Executable"},
                files=[("files", ("malware.exe", b"MZ\x90\x00fake", "application/octet-stream"))],
            )
            assert r_bad_file.status_code == 400

            # PDF disguised as .png should also be rejected
            r_spoof_file = await ac.post(
                f"/api/v1/competitions/{comp_id}/submissions",
                headers=a1_headers,
                data={"field_names": "artwork_image", "title": "Spoofed PNG"},
                files=[("files", ("fake.png", b"%PDF-1.4 fake", "image/png"))],
            )
            assert r_spoof_file.status_code == 400

            with patch(
                "app.api.routes.advanced_competitions.upload_image",
                side_effect=[
                    f"https://res.cloudinary.com/testcloud/image/upload/art1_{uid}.png",
                    f"https://res.cloudinary.com/testcloud/image/upload/art2_{uid}.png",
                ],
            ):
                r_sub1 = await ac.post(
                    f"/api/v1/competitions/{comp_id}/submissions",
                    headers=a1_headers,
                    data={
                        "field_names": "artwork_image",
                        "title": "Sunset Over Howrah",
                        "description": "Oil on canvas",
                    },
                    files=[("files", ("howrah.png", TINY_PNG, "image/png"))],
                )
                assert r_sub1.status_code == 200, f"Artist 1 submit failed: {r_sub1.text}"
                sub1_data = r_sub1.json()
                sub1_id = sub1_data["submission_id"]
                assert sub1_data["artwork_url"].endswith(f"art1_{uid}.png")
                assert sub1_data["title"] == "Sunset Over Howrah"
                assert sub1_data["is_published_for_voting"] is False

                r_sub2 = await ac.post(
                    f"/api/v1/competitions/{comp_id}/submissions",
                    headers=a2_headers,
                    data={
                        "field_names": "artwork",  # alias resolution test
                        "title": "Monsoon Streets",
                        "description": "Watercolor",
                    },
                    files=[("files", ("monsoon.png", TINY_PNG, "image/png"))],
                )
                assert r_sub2.status_code == 200, f"Artist 2 submit failed: {r_sub2.text}"
                sub2_data = r_sub2.json()
                sub2_id = sub2_data["submission_id"]
                assert sub2_data["artwork_url"].endswith(f"art2_{uid}.png")

            # ── 4. Admin sees how many candidates participated & views their uploaded pictures ──
            r_admin_parts = await ac.get(
                f"/api/admin/advanced-competitions/{comp_id}/participants",
                headers=admin_headers,
            )
            assert r_admin_parts.status_code == 200
            parts_json = r_admin_parts.json()
            assert parts_json["confirmed_count"] == 2
            assert parts_json["submissions_count"] == 2
            assert all(p["has_submitted"] is True and p["artwork_url"] for p in parts_json["participants"])

            r_admin_subs = await ac.get(
                f"/api/admin/advanced-competitions/{comp_id}/submissions",
                headers=admin_headers,
            )
            assert r_admin_subs.status_code == 200
            subs_json = r_admin_subs.json()
            assert subs_json["total_candidates_participated"] == 2
            assert subs_json["total_submissions"] == 2
            assert subs_json["published_submissions_count"] == 0
            assert len(subs_json["submissions"]) == 2
            urls_seen = {s["artwork_url"] for s in subs_json["submissions"]}
            assert f"https://res.cloudinary.com/testcloud/image/upload/art1_{uid}.png" in urls_seen
            assert f"https://res.cloudinary.com/testcloud/image/upload/art2_{uid}.png" in urls_seen

            # ── 5. BEFORE Admin Publishes: Normal users CANNOT see pics or vote ──
            r_pub_before = await ac.get(f"/api/v1/competitions/{comp_id}/submissions")
            assert r_pub_before.status_code == 200
            pub_before = r_pub_before.json()
            assert pub_before["submissions_published"] is False
            assert pub_before["submissions"] == []

            r_vote_before = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub1_id, "source": "WEBSITE"},
                headers=v1_headers,
            )
            assert r_vote_before.status_code == 400
            assert "not been published" in r_vote_before.json()["detail"].lower()

            # ── 6. Admin Publishes Submissions (only allowed AFTER registration_deadline passes) ──
            await competition_collection.update_one(
                {"_id": ObjectId(comp_id)},
                {"$set": {"registration_deadline": (now - timedelta(minutes=5)).isoformat()}},
            )
            r_pub_action = await ac.post(
                f"/api/admin/advanced-competitions/{comp_id}/submissions/publish",
                json={"open_voting": True, "publish_competition": True},
                headers=admin_headers,
            )
            assert r_pub_action.status_code == 200, f"Publish submissions failed: {r_pub_action.text}"
            assert r_pub_action.json()["total_published_submissions"] == 2

            # ── 7. Normal Website Users View Art Gallery & Vote ──
            # Anonymous website user sees both uploaded art pictures
            r_pub_anon = await ac.get(f"/api/v1/competitions/{comp_id}/gallery")
            assert r_pub_anon.status_code == 200
            gal_anon = r_pub_anon.json()
            assert gal_anon["submissions_published"] is True
            assert gal_anon["can_vote"] is True
            assert gal_anon["total_submissions"] == 2
            assert len(gal_anon["submissions"]) == 2

            # Participant cannot vote for themselves or others
            r_self_vote = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub1_id, "source": "WEBSITE"},
                headers=a1_headers,
            )
            assert r_self_vote.status_code == 400

            # Voter 1 & Voter 2 vote for Artist 2 (2 votes), Voter 3 votes for Artist 1 (1 vote)
            r_v1 = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub2_id, "source": "WEBSITE"},
                headers=v1_headers,
            )
            assert r_v1.status_code == 200, f"Voter 1 failed: {r_v1.text}"
            assert r_v1.json()["audience_votes"] == 1

            r_v2 = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub2_id, "source": "WEBSITE"},
                headers=v2_headers,
            )
            assert r_v2.status_code == 200
            assert r_v2.json()["audience_votes"] == 2

            r_v3 = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub1_id, "source": "WEBSITE"},
                headers=v3_headers,
            )
            assert r_v3.status_code == 200

            # Duplicate vote blocked
            r_v1_dup = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub2_id, "source": "WEBSITE"},
                headers=v1_headers,
            )
            assert r_v1_dup.status_code == 400

            # Authenticated voter viewing gallery sees has_voted=True for Artist 2
            r_gal_v1 = await ac.get(
                f"/api/v1/competitions/{comp_id}/submissions",
                headers=v1_headers,
            )
            assert r_gal_v1.status_code == 200
            entries = r_gal_v1.json()["submissions"]
            a2_entry = next(e for e in entries if e["submission_id"] == sub2_id)
            a1_entry = next(e for e in entries if e["submission_id"] == sub1_id)
            assert a2_entry["has_voted"] is True
            assert a2_entry["audience_votes"] == 2
            assert a1_entry["has_voted"] is False
            assert a1_entry["audience_votes"] == 1

            # ── 8. Vote-Only Selection (Judging is OFF): Standard Lifecycle + Finalize-by-Votes ──
            # Close voting -> Start finalization -> Approve -> Publish
            r_close_v = await ac.post(f"/api/admin/advanced-competitions/{comp_id}/voting/close", headers=admin_headers)
            assert r_close_v.status_code == 200

            # Voting after closing must be rejected!
            r_vote_closed = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub1_id, "source": "WEBSITE"},
                headers=v1_headers,
            )
            assert r_vote_closed.status_code == 400

            r_fin = await ac.post(f"/api/admin/advanced-competitions/{comp_id}/finalization/start", headers=admin_headers)
            assert r_fin.status_code == 200, f"Finalization start failed: {r_fin.text}"
            assert r_fin.json()["ranking_mode"] == "AUDIENCE_VOTING_ONLY"
            assert r_fin.json()["total_ranked"] == 2

            r_app = await ac.post(f"/api/admin/advanced-competitions/{comp_id}/results/approve", headers=admin_headers)
            assert r_app.status_code == 200, f"Results approve failed: {r_app.text}"
            assert r_app.json()["total_ranked"] == 2
            assert r_app.json()["leaderboard"][0]["participant_id"] == artist2_email
            assert r_app.json()["leaderboard"][0]["rank"] == 1
            assert r_app.json()["leaderboard"][0]["audience_votes"] == 2

            r_pub_res = await ac.post(f"/api/admin/advanced-competitions/{comp_id}/results/publish", headers=admin_headers)
            assert r_pub_res.status_code == 200

            # Public users check results & winners
            r_winners = await ac.get(f"/api/v1/competitions/{comp_id}/winners")
            assert r_winners.status_code == 200
            win_data = r_winners.json()
            assert win_data["ranking_mode"] == "AUDIENCE_VOTING_ONLY"
            assert win_data["winners"][0]["participant_id"] == artist2_email
            assert win_data["winners"][0]["rank"] == 1
            assert win_data["winners"][0]["audience_votes"] == 2
            assert win_data["winners"][1]["participant_id"] == artist1_email
            assert win_data["winners"][1]["rank"] == 2
            assert win_data["winners"][1]["audience_votes"] == 1

            # Also verify 1-click finalize-by-votes works cleanly
            r_fin_votes = await ac.post(
                f"/api/admin/advanced-competitions/{comp_id}/results/finalize-by-votes",
                json={"top_n_winners": 2, "publish_results": True, "close_voting": True},
                headers=admin_headers,
            )
            assert r_fin_votes.status_code == 200
            assert r_fin_votes.json()["winners"][0]["participant_id"] == artist2_email

            # ── 9. Admin upload-photo (WhatsApp/RAW/HEIC) & delete-all-photos (Cloudinary + DB cleanup, keeps users/votes) ──
            reg1_doc = await competition_registration_collection.find_one({"registration_reference": ref1})
            assert reg1_doc is not None
            with patch(
                "app.services.cloudinary_srv.upload_image",
                return_value=f"https://res.cloudinary.com/testcloud/image/upload/admin_art_{uid}.webp",
            ), patch(
                "app.api.routes.admin_competitions.delete_cloudinary_asset_by_url",
                return_value=True,
            ):
                r_admin_up = await ac.post(
                    f"/api/admin/advanced-competitions/{comp_id}/participants/{str(reg1_doc['_id'])}/upload-photo",
                    files={"file": ("whatsapp_art.heic", TINY_PNG, "application/octet-stream")},
                    headers=admin_headers,
                )
                assert r_admin_up.status_code == 200, f"Admin upload-photo failed: {r_admin_up.text}"
                assert r_admin_up.json()["artwork_url"].endswith(f"admin_art_{uid}.webp")

            with patch(
                "app.api.routes.admin_competitions.delete_cloudinary_asset_by_url",
                return_value=True,
            ) as mock_del:
                r_del_photos = await ac.delete(
                    f"/api/admin/advanced-competitions/{comp_id}/delete-all-photos",
                    headers=admin_headers,
                )
                assert r_del_photos.status_code == 200, f"Delete all photos failed: {r_del_photos.text}"
                del_json = r_del_photos.json()
                assert del_json["success"] is True
                assert del_json["cleared_submissions"] == 2
                assert del_json["deleted_photo_files"] >= 2
                assert mock_del.call_count >= 2

            # Registrations & votes MUST remain intact after delete-all-photos
            assert await competition_registration_collection.count_documents({"competition_id": comp_id}) == 2
            assert await audience_vote_collection.count_documents({"competition_id": comp_id}) == 3
            cleared_sub1 = await competition_submission_collection.find_one({"_id": ObjectId(sub1_id)})
            assert cleared_sub1.get("artwork_url") is None
            assert cleared_sub1.get("image_urls") == []
            assert cleared_sub1.get("files") == {}

    finally:
        if comp_id:
            await competition_collection.delete_one({"_id": ObjectId(comp_id)})
            await competition_registration_collection.delete_many({"competition_id": comp_id})
            await competition_submission_collection.delete_many({"competition_id": comp_id})
            await audience_vote_collection.delete_many({"competition_id": comp_id})
            await leaderboard_result_collection.delete_many({"competition_id": comp_id})
            await db["result_snapshots"].delete_many({"competition_id": comp_id})
        await admin_collection.delete_one({"email": admin_email})
        await user_collection.delete_many({"email": {"$in": all_users}})
