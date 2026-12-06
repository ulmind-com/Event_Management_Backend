import io
import pytest
from bson import ObjectId
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient

from app.main import app
from app.core.admin_auth import get_current_admin


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, *args, **kwargs):
        return self

    async def to_list(self, length=None):
        return list(self._docs[:length] if length is not None else self._docs)


def test_admin_upload_music_for_cash_participant_without_prior_submission():
    comp_oid = ObjectId()
    reg_oid = ObjectId()
    sub_oid = ObjectId()
    comp_id = str(comp_oid)
    reg_id = str(reg_oid)

    comp_doc = {
        "_id": comp_oid,
        "title": "Nrityashastra",
        "allow_audio_upload": True,
        "dynamic_submission_fields": [{"name": "Performance Music", "type": "AUDIO", "required": True}],
        "live_stage": None,
    }
    reg_doc = {
        "_id": reg_oid,
        "competition_id": comp_id,
        "user_email": "cashdancer@example.com",
        "user_name": "Riya Sen",
        "category": "Solo",
        "payment_method": "CASH",
        "payment_status": "PENDING",
    }

    mock_comp_col = MagicMock()
    mock_comp_col.find_one = AsyncMock(return_value=comp_doc)
    mock_comp_col.update_one = AsyncMock()

    mock_reg_col = MagicMock()
    mock_reg_col.find_one = AsyncMock(return_value=reg_doc)
    mock_reg_col.update_one = AsyncMock()

    mock_sub_col = MagicMock()
    mock_sub_col.find = MagicMock(return_value=_FakeCursor([]))
    insert_res = MagicMock()
    insert_res.inserted_id = sub_oid
    mock_sub_col.insert_one = AsyncMock(return_value=insert_res)

    ogg_bytes = b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00OpusHead\x01\x01" + b"\x00" * 64
    playable_mp3 = "https://res.cloudinary.com/demo/video/upload/v1/eventora/submissions/riya.mp3"

    app.dependency_overrides[get_current_admin] = lambda: {"email": "superadmin@uti.com", "role": "SUPER_ADMIN"}
    try:
        with patch("app.api.routes.admin_competitions.competition_collection", mock_comp_col), \
             patch("app.api.routes.admin_competitions.competition_registration_collection", mock_reg_col), \
             patch("app.api.routes.admin_competitions.competition_submission_collection", mock_sub_col), \
             patch("app.api.routes.admin_competitions.upload_audio", return_value=playable_mp3) as up_mock, \
             patch("app.api.routes.admin_competitions.log_admin_action", new=AsyncMock()), \
             patch("app.api.routes.admin_competitions.ws_manager.broadcast_to_competition", new=AsyncMock()):
            client = TestClient(app)
            resp = client.post(
                f"/api/admin/advanced-competitions/{comp_id}/participants/{reg_id}/upload-music",
                files={"file": ("WhatsApp Audio.opus", io.BytesIO(ogg_bytes), "application/octet-stream")},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["success"] is True
            assert data["is_replace"] is False
            assert data["audio_url"] == playable_mp3
            assert data["field_name"] == "Performance Music"
            assert data["files"] == {"Performance Music": playable_mp3}
            up_mock.assert_called_once()
            mock_sub_col.insert_one.assert_awaited_once()
            mock_reg_col.update_one.assert_awaited_once()
    finally:
        app.dependency_overrides.clear()


def test_admin_replace_music_preserves_non_audio_files_and_syncs_stage():
    comp_oid = ObjectId()
    reg_oid = ObjectId()
    sub_oid = ObjectId()
    comp_id = str(comp_oid)
    reg_id = str(reg_oid)

    comp_doc = {
        "_id": comp_oid,
        "title": "Nrityashastra",
        "live_stage": {"current_performer": {"user_email": "dancer@example.com"}},
    }
    reg_doc = {
        "_id": reg_oid,
        "competition_id": comp_id,
        "user_email": "dancer@example.com",
        "user_name": "Arjun Das",
        "category": "Solo",
    }
    existing_sub = {
        "_id": sub_oid,
        "competition_id": comp_id,
        "user_email": "dancer@example.com",
        "status": "APPROVED",
        "audio_url": "https://res.cloudinary.com/demo/video/upload/v1/old_track.mp3",
        "files": {
            "Audition Song": "https://res.cloudinary.com/demo/video/upload/v1/old_track.mp3",
            "Stage Costume Photo": "https://res.cloudinary.com/demo/image/upload/v1/costume.jpg",
        },
    }

    mock_comp_col = MagicMock()
    mock_comp_col.find_one = AsyncMock(return_value=comp_doc)
    mock_comp_col.update_one = AsyncMock()

    mock_reg_col = MagicMock()
    mock_reg_col.find_one = AsyncMock(return_value=reg_doc)
    mock_reg_col.update_one = AsyncMock()

    mock_sub_col = MagicMock()
    mock_sub_col.find = MagicMock(return_value=_FakeCursor([existing_sub]))
    mock_sub_col.update_one = AsyncMock()

    m4a_bytes = b"\x00\x00\x00\x1cftypM4A \x00\x00\x00\x00M4A mp42isom" + b"\x00" * 64
    new_mp3 = "https://res.cloudinary.com/demo/video/upload/v2/new_track.mp3"
    broadcast_spy = AsyncMock()

    app.dependency_overrides[get_current_admin] = lambda: {"email": "superadmin@uti.com", "role": "SUPER_ADMIN"}
    try:
        with patch("app.api.routes.admin_competitions.competition_collection", mock_comp_col), \
             patch("app.api.routes.admin_competitions.competition_registration_collection", mock_reg_col), \
             patch("app.api.routes.admin_competitions.competition_submission_collection", mock_sub_col), \
             patch("app.api.routes.admin_competitions.upload_audio", return_value=new_mp3), \
             patch("app.api.routes.admin_competitions.log_admin_action", new=AsyncMock()), \
             patch("app.api.routes.admin_competitions.ws_manager.broadcast_to_competition", broadcast_spy):
            client = TestClient(app)
            resp = client.post(
                f"/api/admin/advanced-competitions/{comp_id}/participants/{reg_id}/upload-music",
                files={"file": ("FinalMix.m4a", io.BytesIO(m4a_bytes), "audio/mp4")},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["is_replace"] is True
            assert data["audio_url"] == new_mp3
            # Old audio entry is cleanly replaced, while non-audio image remains
            assert data["files"] == {
                "Stage Costume Photo": "https://res.cloudinary.com/demo/image/upload/v1/costume.jpg",
                "Audition Audio Track": new_mp3,
            }
            mock_sub_col.update_one.assert_awaited_once()
            mock_comp_col.update_one.assert_awaited_once()
            broadcast_spy.assert_awaited_once()
    finally:
        app.dependency_overrides.clear()


def test_admin_upload_music_matches_string_competition_id_when_bson_oid_also_present():
    comp_oid = ObjectId()
    reg_oid = ObjectId()
    sub_oid = ObjectId()
    comp_id = str(comp_oid)
    reg_id = str(reg_oid)

    comp_doc = {"_id": comp_oid, "title": "Nrityashastra"}
    reg_doc = {
        "_id": reg_oid,
        "competition_id": comp_id,  # stored as string in MongoDB
        "user_email": "stringcomp@example.com",
        "user_name": "Sana Roy",
    }

    async def strict_find_one(query, *args, **kwargs):
        comp_in = query.get("competition_id", {}).get("$in", [])
        id_in = query.get("_id", {}).get("$in", [])
        # Must preserve BOTH exact str and ObjectId types inside $in
        assert any(isinstance(v, str) and v == comp_id for v in comp_in), f"Missing str comp_id in {comp_in}"
        assert any(isinstance(v, ObjectId) and v == comp_oid for v in comp_in), f"Missing ObjectId in {comp_in}"
        if reg_doc["competition_id"] in comp_in and reg_doc["_id"] in id_in:
            return reg_doc
        return None

    mock_comp_col = MagicMock()
    mock_comp_col.find_one = AsyncMock(return_value=comp_doc)
    mock_comp_col.update_one = AsyncMock()

    mock_reg_col = MagicMock()
    mock_reg_col.find_one = AsyncMock(side_effect=strict_find_one)
    mock_reg_col.update_one = AsyncMock()

    mock_sub_col = MagicMock()
    mock_sub_col.find = MagicMock(return_value=_FakeCursor([]))
    insert_res = MagicMock()
    insert_res.inserted_id = sub_oid
    mock_sub_col.insert_one = AsyncMock(return_value=insert_res)

    mp3_bytes = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 64
    playable_mp3 = "https://res.cloudinary.com/demo/video/upload/v1/eventora/submissions/sana.mp3"

    app.dependency_overrides[get_current_admin] = lambda: {"email": "superadmin@uti.com", "role": "SUPER_ADMIN"}
    try:
        with patch("app.api.routes.admin_competitions.competition_collection", mock_comp_col), \
             patch("app.api.routes.admin_competitions.competition_registration_collection", mock_reg_col), \
             patch("app.api.routes.admin_competitions.competition_submission_collection", mock_sub_col), \
             patch("app.api.routes.admin_competitions.upload_audio", return_value=playable_mp3), \
             patch("app.api.routes.admin_competitions.log_admin_action", new=AsyncMock()), \
             patch("app.api.routes.admin_competitions.ws_manager.broadcast_to_competition", new=AsyncMock()):
            client = TestClient(app)
            resp = client.post(
                f"/api/admin/advanced-competitions/{comp_id}/participants/{reg_id}/upload-music",
                files={"file": ("track.mp3", io.BytesIO(mp3_bytes), "audio/mpeg")},
            )
            assert resp.status_code == 200
            assert resp.json()["audio_url"] == playable_mp3
    finally:
        app.dependency_overrides.clear()
