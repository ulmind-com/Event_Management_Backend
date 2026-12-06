import io
import os
import wave
import struct
import math
import pytest
from bson import ObjectId
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi import UploadFile
from fastapi.testclient import TestClient

from app.main import app
from app.api.deps import get_current_user
from app.services.audio_validator import AudioValidator


@pytest.mark.asyncio
async def test_audio_validator_accepts_whatsapp_and_standard_formats():
    # Ogg/Opus WhatsApp voice note (often reported as audio/ogg or application/octet-stream)
    ogg_header = b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00OpusHead\x01\x01" + b"\x00" * 32
    f_opus = UploadFile(filename="WhatsApp Audio 2026.opus", file=io.BytesIO(ogg_header), headers={"content-type": "application/octet-stream"})
    await AudioValidator.validate_audio_file(f_opus, "Audition Audio Track")

    # M4A (AAC inside MP4 container)
    m4a_header = b"\x00\x00\x00\x1cftypM4A \x00\x00\x00\x00M4A mp42isom" + b"\x00" * 32
    f_m4a = UploadFile(filename="song.m4a", file=io.BytesIO(m4a_header), headers={"content-type": "audio/mp4"})
    await AudioValidator.validate_audio_file(f_m4a, "Audition Audio Track")

    # WAV (RIFF WAVE)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"".join(struct.pack("<h", int(500 * math.sin(2 * math.pi * 440 * i / 8000))) for i in range(400)))
    buf.seek(0)
    f_wav = UploadFile(filename="track.wav", file=buf, headers={"content-type": "audio/wav"})
    await AudioValidator.validate_audio_file(f_wav, "Audition Audio Track")

    # AMR (WhatsApp/phone voice note)
    amr_header = b"#!AMR\n" + b"\x00" * 32
    f_amr = UploadFile(filename="voice.amr", file=io.BytesIO(amr_header), headers={"content-type": "audio/amr"})
    await AudioValidator.validate_audio_file(f_amr, "Audition Audio Track")

    # Parameterized application/ogg; codecs=opus MIME
    f_ogg_param = UploadFile(filename="voice.ogg", file=io.BytesIO(ogg_header), headers={"content-type": "application/ogg; codecs=opus"})
    await AudioValidator.validate_audio_file(f_ogg_param, "Audition Audio Track")

    # M4A reported as video/mp4 by browser/OS
    f_m4a_v = UploadFile(filename="song.m4a", file=io.BytesIO(m4a_header), headers={"content-type": "video/mp4"})
    await AudioValidator.validate_audio_file(f_m4a_v, "Audition Audio Track")

    # AAC reported as audio/vnd.dlna.adts on Windows
    f_aac = UploadFile(filename="track.aac", file=io.BytesIO(b"\xff\xf1\x50\x80\x02\x1f\xfc" + b"\x00" * 32), headers={"content-type": "audio/vnd.dlna.adts"})
    await AudioValidator.validate_audio_file(f_aac, "Audition Audio Track")

    # Admin audio upload allows .mp4 audio containers when allow_mp4_audio=True
    f_mp4_admin = UploadFile(filename="stage_track.mp4", file=io.BytesIO(m4a_header), headers={"content-type": "video/mp4"})
    await AudioValidator.validate_audio_file(f_mp4_admin, "Audition Audio Track", allow_mp4_audio=True)

    # MPEG / MPG / MOV / AVI video containers are accepted for auto-conversion to MP3 audio
    mpeg_header = b"\x00\x00\x01\xba" + b"\x00" * 32
    f_mpeg = UploadFile(filename="dance_track.mpeg", file=io.BytesIO(mpeg_header), headers={"content-type": "video/mpeg"})
    await AudioValidator.validate_audio_file(f_mpeg, "Audition Audio Track")

    f_mov = UploadFile(filename="stage_song.mov", file=io.BytesIO(m4a_header), headers={"content-type": "video/quicktime"})
    await AudioValidator.validate_audio_file(f_mov, "Audition Audio Track")

    avi_header = b"RIFF\x24\x00\x00\x00AVI " + b"\x00" * 32
    f_avi = UploadFile(filename="clip.avi", file=io.BytesIO(avi_header), headers={"content-type": "video/x-msvideo"})
    await AudioValidator.validate_audio_file(f_avi, "Audition Audio Track")

    # Fake PNG masquerading as .opus must still be rejected
    fake_png = UploadFile(filename="fake.opus", file=io.BytesIO(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32), headers={"content-type": "audio/ogg"})
    with pytest.raises(Exception) as exc:
        await AudioValidator.validate_audio_file(fake_png, "Audition Audio Track")
    assert exc.value.status_code == 400


def test_submit_competition_accepts_whatsapp_opus_and_returns_playable_mp3():
    comp_oid = ObjectId()
    user_doc = {"email": "dancer@example.com", "role": "USER"}

    comp_doc = {
        "_id": comp_oid,
        "title": "Nrityashastra",
        "allow_audio_upload": True,
        "allow_video_link": False,
        "allow_file_upload": False,
        "submission_formats": ["AUDIO"],
        "dynamic_submission_fields": [
            {"name": "Audition Audio Track", "type": "AUDIO", "required": True}
        ],
    }
    reg_doc = {
        "_id": ObjectId(),
        "competition_id": str(comp_oid),
        "user_email": "dancer@example.com",
        "status": "CONFIRMED",
        "payment_status": "PAID",
        "category": "Solo",
    }

    mock_comp_col = MagicMock()
    mock_comp_col.find_one = AsyncMock(return_value=comp_doc)
    mock_comp_col.update_one = AsyncMock()

    mock_reg_col = MagicMock()
    mock_reg_col.find_one = AsyncMock(return_value=reg_doc)
    mock_reg_col.update_many = AsyncMock()

    mock_sub_cursor = MagicMock()
    mock_sub_cursor.to_list = AsyncMock(return_value=[])
    mock_sub_col = MagicMock()
    mock_sub_col.find.return_value = mock_sub_cursor
    mock_sub_col.insert_one = AsyncMock(return_value=MagicMock(inserted_id=ObjectId()))

    normalized_mp3_url = "https://res.cloudinary.com/mkbilzxz/video/upload/v1/eventora/submissions/track.mp3"

    app.dependency_overrides[get_current_user] = lambda: user_doc
    try:
        with (
            patch("app.api.routes.advanced_competitions.competition_collection", mock_comp_col),
            patch("app.api.routes.advanced_competitions.competition_registration_collection", mock_reg_col),
            patch("app.api.routes.advanced_competitions.competition_submission_collection", mock_sub_col),
            patch("app.api.routes.advanced_competitions.upload_audio", return_value=normalized_mp3_url) as up_mock,
            patch("app.api.routes.advanced_competitions.ws_manager.broadcast_to_competition", new=AsyncMock()),
        ):
            client = TestClient(app)
            ogg_bytes = b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00OpusHead\x01\x01" + b"\x00" * 64
            resp = client.post(
                f"/api/v1/competitions/{comp_oid}/submissions",
                files={"files": ("WhatsApp-Audio.opus", ogg_bytes, "application/octet-stream")},
                data={"field_names": "Audition Audio Track"},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["audio_url"] == normalized_mp3_url
        assert body["submission_url"] == normalized_mp3_url
        up_mock.assert_called_once()
    finally:
        app.dependency_overrides.clear()


def test_submit_competition_accepts_mpeg_video_and_converts_to_mp3():
    comp_oid = ObjectId()
    user_doc = {"email": "dancer@example.com", "role": "USER"}

    comp_doc = {
        "_id": comp_oid,
        "title": "Nrityashastra",
        "allow_audio_upload": True,
        "allow_video_link": False,
        "allow_file_upload": False,
        "submission_formats": ["AUDIO"],
        "dynamic_submission_fields": [
            {"name": "Audition Audio Track", "type": "AUDIO", "required": True}
        ],
    }
    reg_doc = {
        "_id": ObjectId(),
        "competition_id": str(comp_oid),
        "user_email": "dancer@example.com",
        "status": "CONFIRMED",
        "payment_status": "PAID",
        "category": "Solo",
    }

    mock_comp_col = MagicMock()
    mock_comp_col.find_one = AsyncMock(return_value=comp_doc)
    mock_comp_col.update_one = AsyncMock()

    mock_reg_col = MagicMock()
    mock_reg_col.find_one = AsyncMock(return_value=reg_doc)
    mock_reg_col.update_many = AsyncMock()

    mock_sub_cursor = MagicMock()
    mock_sub_cursor.to_list = AsyncMock(return_value=[])
    mock_sub_col = MagicMock()
    mock_sub_col.find.return_value = mock_sub_cursor
    mock_sub_col.insert_one = AsyncMock(return_value=MagicMock(inserted_id=ObjectId()))

    converted_mp3_url = "https://res.cloudinary.com/mkbilzxz/video/upload/v1/eventora/submissions/dance.mp3"

    app.dependency_overrides[get_current_user] = lambda: user_doc
    try:
        with (
            patch("app.api.routes.advanced_competitions.competition_collection", mock_comp_col),
            patch("app.api.routes.advanced_competitions.competition_registration_collection", mock_reg_col),
            patch("app.api.routes.advanced_competitions.competition_submission_collection", mock_sub_col),
            patch("app.api.routes.advanced_competitions.upload_audio", return_value=converted_mp3_url) as up_mock,
            patch("app.api.routes.advanced_competitions.ws_manager.broadcast_to_competition", new=AsyncMock()),
        ):
            client = TestClient(app)
            mpeg_bytes = b"\x00\x00\x01\xba" + b"\x00" * 64
            resp = client.post(
                f"/api/v1/competitions/{comp_oid}/submissions",
                files={"files": ("StagePerformance.mpeg", mpeg_bytes, "video/mpeg")},
                data={"field_names": "Audition Audio Track"},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["audio_url"] == converted_mp3_url
        assert body["submission_url"] == converted_mp3_url
        up_mock.assert_called_once()
    finally:
        app.dependency_overrides.clear()
