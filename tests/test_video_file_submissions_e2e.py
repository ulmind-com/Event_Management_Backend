import io
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from bson import ObjectId
from fastapi import HTTPException, UploadFile
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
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
from app.services.audio_validator import AudioValidator
from app.services.cloudinary_srv import upload_video

MP4_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41" + b"\x00" * 64
MOV_BYTES = b"\x00\x00\x00\x14ftypqt  \x20\x05\x03\x00qt  " + b"\x00" * 64
AVI_BYTES = b"RIFF\x24\x00\x00\x00AVI LIST\x10\x00\x00\x00hdrlavih" + b"\x00" * 64
MKV_BYTES = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\xf7\x81\x01\x42\xf2\x81\x04matroska" + b"\x00" * 64
FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
FAKE_PDF = b"%PDF-1.4 fake document" + b"\x00" * 32


@pytest.mark.asyncio
async def test_video_validator_accepts_mp4_mov_avi_mkv_and_rejects_spoofs():
    valid_cases = [
        ("dance.mp4", MP4_BYTES, "video/mp4"),
        ("audition.mov", MOV_BYTES, "video/quicktime"),
        ("stage.avi", AVI_BYTES, "video/x-msvideo"),
        ("clip.mkv", MKV_BYTES, "video/x-matroska"),
        ("mobile_mkv.mkv", MKV_BYTES, "application/octet-stream"),
    ]
    for fname, payload, ctype in valid_cases:
        uf = UploadFile(
            filename=fname,
            file=io.BytesIO(payload),
            headers={"content-type": ctype},
        )
        await AudioValidator.validate_video_file(uf, "video_file")

    spoof_cases = [
        ("fake.mp4", FAKE_PNG, "video/mp4", "PNG image"),
        ("fake.mov", FAKE_PDF, "video/quicktime", "PDF document"),
        ("fake.avi", b"<!DOCTYPE html><html><body>not a video</body></html>", "video/x-msvideo", "HTML/XML"),
        ("empty.mkv", b"", "video/x-matroska", "empty"),
        ("image.png", FAKE_PNG, "image/png", "Unsupported video format"),
    ]
    for fname, payload, ctype, err_sub in spoof_cases:
        uf = UploadFile(
            filename=fname,
            file=io.BytesIO(payload),
            headers={"content-type": ctype},
        )
        with pytest.raises(HTTPException) as exc:
            await AudioValidator.validate_video_file(uf, "video_file")
        assert exc.value.status_code == 400
        assert err_sub.lower() in exc.value.detail.lower()


def test_cloudinary_upload_video_uses_video_resource_and_large_chunking():
    cloud = settings.CLOUDINARY_CLOUD_NAME or "demo_cloud"
    small_resp = {"secure_url": f"https://res.cloudinary.com/{cloud}/video/upload/v1/eventora/submissions/videos/dance.mp4"}
    large_resp = {"secure_url": f"https://res.cloudinary.com/{cloud}/video/upload/v1/eventora/submissions/videos/big.mov"}

    with (
        patch.object(settings, "CLOUDINARY_CLOUD_NAME", cloud),
        patch.object(settings, "CLOUDINARY_API_KEY", "test_key"),
        patch("app.services.cloudinary_srv.cloudinary.uploader.upload", return_value=small_resp) as up_mock,
        patch("app.services.cloudinary_srv.cloudinary.uploader.upload_large", return_value=large_resp) as large_mock,
    ):
        url_small = upload_video(MP4_BYTES, filename="dance.mp4")
        assert url_small == small_resp["secure_url"]
        up_mock.assert_called_once()
        assert up_mock.call_args.kwargs["resource_type"] == "video"

        big_stream = MagicMock()
        big_stream.tell.side_effect = [0, 25 * 1024 * 1024]
        big_stream.seek = MagicMock()
        url_large = upload_video(big_stream, filename="big.mov")
        assert url_large == large_resp["secure_url"]
        large_mock.assert_called_once()
        assert large_mock.call_args.kwargs["resource_type"] == "video"


@pytest.mark.asyncio
async def test_dance_competition_video_uploads_mp4_mov_avi_mkv_e2e():
    uid = str(ObjectId())[:8]
    admin_email = f"admin_vid_{uid}@upgradetalentsindia.in"
    dancer_mp4 = f"dancer_mp4_{uid}@example.com"
    dancer_mov = f"dancer_mov_{uid}@example.com"
    dancer_avi = f"dancer_avi_{uid}@example.com"
    dancer_mkv = f"dancer_mkv_{uid}@example.com"
    voter_email = f"voter_vid_{uid}@example.com"

    created_comp_ids = []
    all_users = [dancer_mp4, dancer_mov, dancer_avi, dancer_mkv, voter_email]

    try:
        await admin_collection.insert_one({"email": admin_email, "name": "Video Admin", "role": "super_admin"})
        for idx, em in enumerate(all_users):
            await user_collection.insert_one({
                "email": em,
                "name": f"Contestant {idx+1}",
                "full_name": f"Dancer {idx+1}" if em != voter_email else "Public Voter",
                "phone_number": f"988880000{idx}",
                "parent_phone_number": f"988881111{idx}",
                "address": "Kolkata, India",
                "date_of_birth": "2001-03-10",
                "role": "USER",
                "is_verified": True,
                "registration_complete": True,
                "is_profile_completed": True,
                "profile_completed": True,
            })

        admin_headers = {"Authorization": f"Bearer {create_access_token({'sub': admin_email, 'type': 'admin', 'role': 'super_admin'})}"}
        headers_map = {
            em: {"Authorization": f"Bearer {create_access_token({'sub': em, 'type': 'user'})}"}
            for em in all_users
        }

        cloud = settings.CLOUDINARY_CLOUD_NAME or "mkbilzxz"
        now = datetime.now(timezone.utc)

        def _fake_upload_video(file_bytes, folder="eventora/submissions/videos", filename=None):
            clean = (filename or "video.mp4").replace(" ", "_")
            return f"https://res.cloudinary.com/{cloud}/video/upload/v1700000000/eventora/submissions/videos/{clean}"

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            # 1. Create Dance competition using allow_video_upload + allow_video_link
            comp_payload = {
                "title": f"All India Dance Video Championship {uid}",
                "description": "Upload .mp4, .mov, .avi, .mkv dance performance videos.",
                "category": "Dance",
                "categories": [{"name": "Solo Dance", "price": 0}],
                "start_date": (now - timedelta(days=1)).isoformat(),
                "end_date": (now + timedelta(days=10)).isoformat(),
                "registration_start_date": (now - timedelta(days=2)).isoformat(),
                "registration_deadline": (now + timedelta(days=5)).isoformat(),
                "submission_deadline": (now + timedelta(days=8)).isoformat(),
                "participation_fee": 0.0,
                "is_published": True,
                "audience_voting_enabled": True,
                "judge_scoring_enabled": False,
                "audience_vote_weight": 100.0,
                "judge_score_weight": 0.0,
                "allow_file_upload": False,
                "allow_video_link": True,
                "allow_video_upload": True,
                "allow_audio_upload": False,
            }
            r_create = await ac.post("/api/admin/advanced-competitions/", json=comp_payload, headers=admin_headers)
            assert r_create.status_code in (200, 201), f"Create failed: {r_create.text}"
            comp_data = r_create.json().get("data") or r_create.json()
            comp_id = comp_data.get("_id") or comp_data.get("id")
            assert comp_id
            created_comp_ids.append(comp_id)
            assert comp_data.get("allow_video_upload") is True

            # Register all 4 dancers
            for em in [dancer_mp4, dancer_mov, dancer_avi, dancer_mkv]:
                r_reg = await ac.post(
                    f"/api/v1/competitions/{comp_id}/register",
                    json={"rules_accepted": True, "category": "Solo Dance"},
                    headers=headers_map[em],
                )
                assert r_reg.status_code == 200, f"Register failed for {em}: {r_reg.text}"

            with patch("app.api.routes.advanced_competitions.upload_video", side_effect=_fake_upload_video) as vid_mock:
                # 2. Negative check: spoofed PNG renamed to .mp4 must fail with 400
                r_spoof = await ac.post(
                    f"/api/v1/competitions/{comp_id}/submissions",
                    headers=headers_map[dancer_mp4],
                    data={"field_names": "video_file", "title": "Spoofed"},
                    files=[("files", ("spoof.mp4", FAKE_PNG, "video/mp4"))],
                )
                assert r_spoof.status_code == 400

                # 3. Upload .mp4, .mov, .avi, .mkv across the 4 contestants (even targeting video_link field!)
                uploads = [
                    (dancer_mp4, "video_file", "solo_round1.mp4", MP4_BYTES, "video/mp4"),
                    (dancer_mov, "video_link", "classical.mov", MOV_BYTES, "video/quicktime"),
                    (dancer_avi, "video_file", "hiphop.avi", AVI_BYTES, "video/x-msvideo"),
                    (dancer_mkv, "video_file", "freestyle.mkv", MKV_BYTES, "video/x-matroska"),
                ]
                for em, fname_field, fname, payload, ctype in uploads:
                    r_sub = await ac.post(
                        f"/api/v1/competitions/{comp_id}/submissions",
                        headers=headers_map[em],
                        data={"field_names": fname_field, "title": f"Entry {fname}"},
                        files=[("files", (fname, payload, ctype))],
                    )
                    assert r_sub.status_code == 200, f"Upload failed for {fname}: {r_sub.text}"
                    body = r_sub.json()
                    assert body["video_url"].endswith(fname)
                    assert body["submission_url"] == body["video_url"]
                    assert body["files"][fname_field] == body["video_url"]

                assert vid_mock.call_count == 4

            # 4. Also test YouTube link submission still works cleanly on video_link
            r_yt = await ac.post(
                f"/api/v1/competitions/{comp_id}/submissions",
                headers=headers_map[dancer_mov],
                data={"field_names": "video_link", "title": "Classical YT"},
                files=[("files", ("video_link.txt", b"https://youtu.be/dQw4w9WgXcQ", "text/plain"))],
            )
            assert r_yt.status_code == 200, f"YT update failed: {r_yt.text}"
            assert r_yt.json()["files"]["video_link"] == "https://youtu.be/dQw4w9WgXcQ"

            # 5. Admin inspects submissions & sees uploaded videos, then publishes gallery
            r_admin_subs = await ac.get(f"/api/admin/advanced-competitions/{comp_id}/submissions", headers=admin_headers)
            assert r_admin_subs.status_code == 200, r_admin_subs.text
            admin_subs_data = r_admin_subs.json()
            assert admin_subs_data["total_submissions"] == 4
            assert all(item.get("video_url") for item in admin_subs_data["submissions"])

            # Registration deadline must have passed before publishing
            await competition_collection.update_one(
                {"_id": ObjectId(comp_id)},
                {"$set": {"registration_deadline": (now - timedelta(minutes=5)).isoformat()}},
            )

            r_pub = await ac.post(
                f"/api/admin/advanced-competitions/{comp_id}/submissions/publish",
                json={"open_voting": True, "publish_competition": True},
                headers=admin_headers,
            )
            assert r_pub.status_code == 200, r_pub.text

            # 6. Public website gallery displays videos & normal user votes for MP4 contestant
            r_pub_gallery = await ac.get(f"/api/v1/competitions/{comp_id}/submissions", headers=headers_map[voter_email])
            assert r_pub_gallery.status_code == 200, r_pub_gallery.text
            gallery_entries = r_pub_gallery.json()["entries"]
            assert len(gallery_entries) == 4
            mp4_entry = next(e for e in gallery_entries if str(e.get("video_url", "")).endswith("solo_round1.mp4"))

            r_vote = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": mp4_entry["submission_id"], "source": "WEBSITE"},
                headers=headers_map[voter_email],
            )
            assert r_vote.status_code == 200, f"Vote failed: {r_vote.text}"

            # 7. Legacy UI configuration compatibility check: competition created with allow_file_upload=True only
            comp2_payload = {
                "title": f"General Talent File Video {uid}",
                "description": "Allow general file upload including .mp4",
                "category": "Dance",
                "start_date": (now - timedelta(days=1)).isoformat(),
                "end_date": (now + timedelta(days=10)).isoformat(),
                "registration_start_date": (now - timedelta(days=2)).isoformat(),
                "registration_deadline": (now + timedelta(days=5)).isoformat(),
                "submission_deadline": (now + timedelta(days=8)).isoformat(),
                "participation_fee": 0.0,
                "is_published": True,
                "audience_voting_enabled": True,
                "judge_scoring_enabled": False,
                "audience_vote_weight": 100.0,
                "judge_score_weight": 0.0,
                "allow_file_upload": True,
                "allow_video_link": False,
                "allow_audio_upload": False,
            }
            r_create2 = await ac.post("/api/admin/advanced-competitions/", json=comp2_payload, headers=admin_headers)
            assert r_create2.status_code in (200, 201), r_create2.text
            comp2_id = (r_create2.json().get("data") or r_create2.json()).get("_id")
            created_comp_ids.append(comp2_id)

            r_reg2 = await ac.post(
                f"/api/v1/competitions/{comp2_id}/register",
                json={"rules_accepted": True},
                headers=headers_map[dancer_mp4],
            )
            assert r_reg2.status_code == 200

            with patch("app.api.routes.advanced_competitions.upload_video", side_effect=_fake_upload_video):
                r_sub2 = await ac.post(
                    f"/api/v1/competitions/{comp2_id}/submissions",
                    headers=headers_map[dancer_mp4],
                    data={"field_names": "file_submission", "title": "General MP4"},
                    files=[("files", ("general_dance.mp4", MP4_BYTES, "video/mp4"))],
                )
                assert r_sub2.status_code == 200, r_sub2.text
                assert r_sub2.json()["video_url"].endswith("general_dance.mp4")

            # 8. Strict IMAGE-only art competition still rejects .mp4
            comp3_payload = {
                "title": f"Image Only Art {uid}",
                "description": "Images only",
                "category": "Art",
                "start_date": (now - timedelta(days=1)).isoformat(),
                "end_date": (now + timedelta(days=10)).isoformat(),
                "registration_start_date": (now - timedelta(days=2)).isoformat(),
                "registration_deadline": (now + timedelta(days=5)).isoformat(),
                "submission_deadline": (now + timedelta(days=8)).isoformat(),
                "participation_fee": 0.0,
                "is_published": True,
                "audience_voting_enabled": True,
                "judge_scoring_enabled": False,
                "audience_vote_weight": 100.0,
                "judge_score_weight": 0.0,
                "allow_image_upload": True,
                "allow_file_upload": False,
                "allow_video_link": False,
                "allow_audio_upload": False,
            }
            r_create3 = await ac.post("/api/admin/advanced-competitions/", json=comp3_payload, headers=admin_headers)
            assert r_create3.status_code in (200, 201), r_create3.text
            comp3_id = (r_create3.json().get("data") or r_create3.json()).get("_id")
            created_comp_ids.append(comp3_id)

            r_reg3 = await ac.post(
                f"/api/v1/competitions/{comp3_id}/register",
                json={"rules_accepted": True},
                headers=headers_map[dancer_mp4],
            )
            assert r_reg3.status_code == 200

            r_sub3 = await ac.post(
                f"/api/v1/competitions/{comp3_id}/submissions",
                headers=headers_map[dancer_mp4],
                data={"field_names": "artwork_image", "title": "Not An Image"},
                files=[("files", ("wrong.mp4", MP4_BYTES, "video/mp4"))],
            )
            assert r_sub3.status_code == 400
            assert "only image files" in r_sub3.json()["detail"].lower()

            # 9. Public gallery exposes explicit media_type and media_files
            assert mp4_entry["media_type"] == "video"
            assert isinstance(mp4_entry.get("media_files"), list) and len(mp4_entry["media_files"]) >= 1
    finally:
        for cid in created_comp_ids:
            if ObjectId.is_valid(str(cid)):
                await competition_collection.delete_one({"_id": ObjectId(str(cid))})
            await competition_registration_collection.delete_many({"competition_id": {"$in": [str(cid), ObjectId(str(cid))] if ObjectId.is_valid(str(cid)) else [str(cid)]}})
            await competition_submission_collection.delete_many({"competition_id": {"$in": [str(cid), ObjectId(str(cid))] if ObjectId.is_valid(str(cid)) else [str(cid)]}})
            await audience_vote_collection.delete_many({"competition_id": {"$in": [str(cid), ObjectId(str(cid))] if ObjectId.is_valid(str(cid)) else [str(cid)]}})
        await user_collection.delete_many({"email": {"$in": all_users}})
        await admin_collection.delete_many({"email": admin_email})


@pytest.mark.asyncio
async def test_audit_image_heic_svg_video_containers_transcode_and_stream_limit():
    # 1. Image formats: HEIC/HEIF/AVIF/TIFF/BMP allowed even with octet-stream; SVG strictly blocked
    heic_hdr = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 32
    for fname, payload, ctype in [
        ("iphone.heic", heic_hdr, "application/octet-stream"),
        ("photo.heif", heic_hdr, "application/octet-stream"),
        ("modern.avif", b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00avifmif1" + b"\x00" * 32, "application/octet-stream"),
        ("scan.tiff", b"II*\x00\x08\x00\x00\x00" + b"\x00" * 32, "application/octet-stream"),
        ("paint.bmp", b"BM\x36\x00\x00\x00\x00\x00\x00\x00" + b"\x00" * 32, "application/octet-stream"),
    ]:
        await AudioValidator.validate_image_file(
            UploadFile(filename=fname, file=io.BytesIO(payload), headers={"content-type": ctype}),
            "artwork_image",
        )

    for fname, payload, ctype in [
        ("xss.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "image/svg+xml"),
        ("spoof.png", b"<svg onload=alert(1)></svg>", "image/png"),
        ("bad.png", FAKE_PDF, "image/png"),
    ]:
        with pytest.raises(HTTPException) as exc:
            await AudioValidator.validate_image_file(
                UploadFile(filename=fname, file=io.BytesIO(payload), headers={"content-type": ctype}),
                "artwork_image",
            )
        assert exc.value.status_code == 400

    # 2. Additional video containers: .rmvb, .asf, .divx, .f4v, .mxf accepted
    for fname, ctype in [
        ("clip.rmvb", "application/vnd.rn-realmedia-vbr"),
        ("clip.asf", "video/x-ms-asf"),
        ("clip.divx", "video/divx"),
        ("clip.f4v", "video/x-f4v"),
        ("clip.mxf", "application/mxf"),
    ]:
        await AudioValidator.validate_video_file(
            UploadFile(filename=fname, file=io.BytesIO(b"\x00\x00\x00\x20" + b"\x00" * 64), headers={"content-type": ctype}),
            "video_file",
        )

    # 3. Video upload > 95 MB rejected cleanly with HTTP 413 during streaming
    big_uf = UploadFile(filename="too_big.mp4", file=io.BytesIO(MP4_BYTES), headers={"content-type": "video/mp4"}, size=96 * 1024 * 1024)
    with pytest.raises(HTTPException) as exc_big:
        await AudioValidator.validate_video_file(big_uf, "video_file")
    assert exc_big.value.status_code == 413

    # 4. Non-native video containers (.avi/.mkv) transcode to MP4 (never resource_type='raw')
    cloud = settings.CLOUDINARY_CLOUD_NAME or "demo_cloud"
    transcoded_resp = {"secure_url": f"https://res.cloudinary.com/{cloud}/video/upload/v1/eventora/submissions/videos/clip.mp4"}
    with (
        patch.object(settings, "CLOUDINARY_CLOUD_NAME", cloud),
        patch.object(settings, "CLOUDINARY_API_KEY", "test_key"),
        patch("app.services.cloudinary_srv.cloudinary.uploader.upload", return_value=transcoded_resp) as up_mock,
    ):
        out_url = upload_video(AVI_BYTES, filename="clip.avi")
        assert out_url == transcoded_resp["secure_url"]
        assert up_mock.call_args.kwargs["resource_type"] == "video"
        assert up_mock.call_args.kwargs.get("format") == "mp4"

    # If upload fails completely for a video, upload_video does NOT fall back to unplayable raw
    with (
        patch.object(settings, "CLOUDINARY_CLOUD_NAME", cloud),
        patch.object(settings, "CLOUDINARY_API_KEY", "test_key"),
        patch("app.services.cloudinary_srv.cloudinary.uploader.upload", side_effect=RuntimeError("codec error")),
    ):
        assert upload_video(AVI_BYTES, filename="broken.avi") is None


@pytest.mark.asyncio
async def test_audit_patch_submission_flags_voting_round_and_case_insensitive_emails():
    uid = str(ObjectId())[:8]
    admin_email = f"admin_audit_{uid}@upgradetalentsindia.in"
    contestant_mixed = f"Contestant.Mixed_{uid}@Example.COM"
    voter_mixed = f"Voter.Mixed_{uid}@Example.COM"
    comp_id = None

    try:
        await admin_collection.insert_one({"email": admin_email, "name": "Audit Admin", "role": "super_admin"})
        await user_collection.insert_many([
            {
                "email": contestant_mixed,
                "name": "Mixed Contestant",
                "full_name": "Mixed Case Contestant",
                "phone_number": "9811100001",
                "parent_phone_number": "9811100002",
                "address": "Kolkata",
                "date_of_birth": "2000-01-01",
                "role": "USER",
                "is_verified": True,
                "registration_complete": True,
                "is_profile_completed": True,
                "profile_completed": True,
            },
            {
                "email": voter_mixed,
                "name": "Mixed Voter",
                "full_name": "Mixed Case Voter",
                "phone_number": "9811100003",
                "parent_phone_number": "9811100004",
                "address": "Kolkata",
                "date_of_birth": "2000-01-01",
                "role": "USER",
                "is_verified": True,
                "registration_complete": True,
                "is_profile_completed": True,
                "profile_completed": True,
            },
        ])

        admin_headers = {"Authorization": f"Bearer {create_access_token({'sub': admin_email, 'type': 'admin', 'role': 'super_admin'})}"}
        voter_lower_headers = {"Authorization": f"Bearer {create_access_token({'sub': voter_mixed.lower(), 'type': 'user'})}"}

        now = datetime.now(timezone.utc)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            comp_payload = {
                "title": f"Audit Check Comp {uid}",
                "description": "Audit PATCH and voting checks",
                "category": "Dance",
                "start_date": (now - timedelta(days=1)).isoformat(),
                "end_date": (now + timedelta(days=10)).isoformat(),
                "registration_start_date": (now - timedelta(days=2)).isoformat(),
                "registration_deadline": (now + timedelta(days=5)).isoformat(),
                "submission_deadline": (now + timedelta(days=8)).isoformat(),
                "participation_fee": 0.0,
                "is_published": True,
                "audience_voting_enabled": True,
                "judge_scoring_enabled": False,
                "audience_vote_weight": 100.0,
                "judge_score_weight": 0.0,
                "allow_image_upload": True,
                "allow_file_upload": False,
                "allow_video_link": False,
                "allow_audio_upload": False,
            }
            r_create = await ac.post("/api/admin/advanced-competitions/", json=comp_payload, headers=admin_headers)
            assert r_create.status_code == 200, r_create.text
            comp_id = r_create.json()["_id"]

            # 1. Partial PATCH with only allow_video_upload=True must update fields & allow_video_upload
            r_patch = await ac.patch(
                f"/api/admin/advanced-competitions/{comp_id}",
                json={"allow_video_upload": True, "allow_image_upload": False},
                headers=admin_headers,
            )
            assert r_patch.status_code == 200, r_patch.text
            patched = await competition_collection.find_one({"_id": ObjectId(comp_id)})
            assert patched["allow_video_upload"] is True
            assert "VIDEO_UPLOAD" in patched["submission_formats"]

            # 2. Legacy submission missing `is_published_for_voting` must NOT accept votes before gallery publish
            sub_res = await competition_submission_collection.insert_one({
                "competition_id": str(comp_id),
                "user_email": contestant_mixed,
                "user_name": "Mixed Case Contestant",
                "files": {"video_file": "https://res.cloudinary.com/mkbilzxz/video/upload/v1/dance.mp4"},
                "video_url": "https://res.cloudinary.com/mkbilzxz/video/upload/v1/dance.mp4",
                "status": "SUBMITTED",
                "submitted_at": now,
            })
            sub_id = str(sub_res.inserted_id)

            r_vote_unpub = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub_id, "source": "WEBSITE"},
                headers=voter_lower_headers,
            )
            assert r_vote_unpub.status_code == 400
            assert "not been published" in r_vote_unpub.json()["detail"].lower()

            # 3. Publish gallery (after registration deadline), seed a Round 1 vote, switch comp to Round 2, vote in Round 2 -> count must reflect Round 2 only
            await competition_collection.update_one(
                {"_id": ObjectId(comp_id)},
                {"$set": {"registration_deadline": (now - timedelta(minutes=5)).isoformat()}},
            )
            r_pub = await ac.post(
                f"/api/admin/advanced-competitions/{comp_id}/submissions/publish",
                json={"open_voting": True, "publish_competition": True},
                headers=admin_headers,
            )
            assert r_pub.status_code == 200

            await audience_vote_collection.insert_one({
                "competition_id": str(comp_id),
                "participant_id": contestant_mixed.lower(),
                "submission_id": sub_id,
                "voter_email": "someone_r1@example.com",
                "voting_power": 5,
                "round_number": 1,
                "created_at": now,
            })
            await competition_collection.update_one({"_id": ObjectId(comp_id)}, {"$set": {"current_round": 2}})

            # Also verify public gallery matches mixed-case user record & marks video media_type
            r_gal = await ac.get(f"/api/v1/competitions/{comp_id}/submissions", headers=voter_lower_headers)
            assert r_gal.status_code == 200, r_gal.text
            gal_entry = r_gal.json()["entries"][0]
            assert gal_entry["media_type"] == "video"
            assert gal_entry["is_verified"] is True

            # Contestant themselves (even in uppercase/lowercase mismatch) must be blocked as participant if voting
            c_headers_lower = {"Authorization": f"Bearer {create_access_token({'sub': contestant_mixed.lower(), 'type': 'user'})}"}
            r_self = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub_id, "source": "WEBSITE"},
                headers=c_headers_lower,
            )
            assert r_self.status_code == 400

            r_vote_r2 = await ac.post(
                f"/api/v1/competitions/{comp_id}/vote",
                json={"participant_id": sub_id, "source": "WEBSITE"},
                headers=voter_lower_headers,
            )
            assert r_vote_r2.status_code == 200, r_vote_r2.text
            # Round 1's 5 votes must NOT bleed into Round 2's audience_votes response!
            assert r_vote_r2.json()["round_number"] == 2
            assert r_vote_r2.json()["audience_votes"] == 1

            # 4. Admin submissions list must also resolve mixed-case user record cleanly
            r_adm_sub = await ac.get(f"/api/admin/advanced-competitions/{comp_id}/submissions", headers=admin_headers)
            assert r_adm_sub.status_code == 200, r_adm_sub.text
            assert r_adm_sub.json()["submissions"][0]["is_verified"] is True

            # 5. Dance competition with allow_audio_upload=False MUST accept .webm & .3gp video uploads
            await competition_registration_collection.insert_one({
                "competition_id": str(comp_id),
                "user_email": contestant_mixed.lower(),
                "status": "CONFIRMED",
                "payment_status": "PAID",
                "category": "Dance",
                "created_at": now,
            })
            webm_bytes = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\xf7\x81\x01\x42\xf2\x81\x04webm" + b"\x00" * 64
            threegp_bytes = b"\x00\x00\x00\x18ftyp3gp5\x00\x00\x02\x003gp5isom" + b"\x00" * 64

            def _fake_v(file_bytes, folder="eventora/submissions/videos", filename=None):
                return f"https://res.cloudinary.com/{settings.CLOUDINARY_CLOUD_NAME or 'mkbilzxz'}/video/upload/v1/eventora/submissions/videos/{filename}"

            with patch("app.api.routes.advanced_competitions.upload_video", side_effect=_fake_v):
                r_webm = await ac.post(
                    f"/api/v1/competitions/{comp_id}/submissions",
                    headers=c_headers_lower,
                    data={"field_names": "video_file", "title": "WebM Dance"},
                    files=[("files", ("dance_clip.webm", webm_bytes, "video/webm"))],
                )
                assert r_webm.status_code == 200, f"WEBM failed: {r_webm.text}"
                assert r_webm.json()["media_type"] == "video"
                assert r_webm.json()["video_url"].endswith("dance_clip.webm")

                r_3gp = await ac.post(
                    f"/api/v1/competitions/{comp_id}/submissions",
                    headers=c_headers_lower,
                    data={"field_names": "video_file", "title": "3GP Dance"},
                    files=[("files", ("mobile_dance.3gp", threegp_bytes, "video/3gpp"))],
                )
                assert r_3gp.status_code == 200, f"3GP failed: {r_3gp.text}"
                assert r_3gp.json()["media_type"] == "video"
                assert r_3gp.json()["video_url"].endswith("mobile_dance.3gp")

            # 6. Verify enrich_competition_submission_config hydrates allow_image_upload
            from app.services.competition_submission_config import enrich_competition_submission_config
            hydrated = enrich_competition_submission_config({
                "submission_format_config": {
                    "allow_file_upload": False,
                    "allow_image_upload": True,
                    "allow_video_link": False,
                    "allow_video_upload": False,
                    "allow_audio_upload": False,
                }
            })
            assert hydrated["allow_image_upload"] is True
    finally:
        if comp_id and ObjectId.is_valid(str(comp_id)):
            await competition_collection.delete_one({"_id": ObjectId(str(comp_id))})
            await competition_registration_collection.delete_many({"competition_id": {"$in": [str(comp_id), ObjectId(str(comp_id))]}})
            await competition_submission_collection.delete_many({"competition_id": {"$in": [str(comp_id), ObjectId(str(comp_id))]}})
            await audience_vote_collection.delete_many({"competition_id": {"$in": [str(comp_id), ObjectId(str(comp_id))]}})
        await user_collection.delete_many({"email": {"$in": [contestant_mixed, voter_mixed]}})
        await admin_collection.delete_many({"email": admin_email})
