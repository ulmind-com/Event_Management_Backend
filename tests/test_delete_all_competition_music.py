from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from bson import ObjectId

from app.services.cloudinary_srv import extract_cloudinary_asset
from app.api.routes.admin_competitions import admin_delete_all_competition_music


class _Cursor:
    def __init__(self, docs):
        self._docs = docs

    async def to_list(self, length=None):
        return list(self._docs)


def test_extract_cloudinary_asset_variants():
    assert extract_cloudinary_asset(
        "https://res.cloudinary.com/demo/video/upload/v1700000000/competitions/music/track_1.mp3"
    ) == ("video", "competitions/music/track_1")

    assert extract_cloudinary_asset(
        "https://res.cloudinary.com/demo/video/upload/ac_mp3/v1700000000/competitions/music/track_2.mp3"
    ) == ("video", "competitions/music/track_2")

    raw_res = extract_cloudinary_asset(
        "https://res.cloudinary.com/demo/raw/upload/v1700000000/competitions/music/track_3.mp3"
    )
    assert raw_res is not None
    assert raw_res[0] == "raw"
    assert "competitions/music/track_3" in raw_res[1]

    assert extract_cloudinary_asset("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is None
    assert extract_cloudinary_asset("") is None


@pytest.mark.asyncio
async def test_admin_delete_all_competition_music_preserves_users_and_non_audio():
    comp_oid = ObjectId()
    comp_id = str(comp_oid)
    audio_1 = "https://res.cloudinary.com/demo/video/upload/v1/comp/audio1.mp3"
    audio_2 = "https://res.cloudinary.com/demo/video/upload/ac_mp3/v9/comp/audio2.mp3"
    video_link = "https://youtube.com/watch?v=abc123"

    comp_doc = {
        "_id": comp_oid,
        "title": "Dance Finals",
        "live_stage": {
            "current_performer": {
                "registration_id": "reg-1",
                "name": "Alice",
                "audio_url": audio_1,
                "submission_url": audio_1,
                "media_type": "audio",
            },
            "lineup": [
                {
                    "registration_id": "reg-2",
                    "name": "Bob",
                    "audio_url": audio_2,
                    "submission_url": audio_2,
                    "video_link": video_link,
                    "media_type": "audio",
                }
            ],
        },
    }

    sub1_oid = ObjectId()
    sub2_oid = ObjectId()
    subs = [
        {
            "_id": sub1_oid,
            "competition_id": comp_id,
            "audio_url": audio_1,
            "submission_url": audio_1,
            "files": {
                "music_track": audio_1,
                "performance_video": video_link,
            },
        },
        {
            "_id": sub2_oid,
            "competition_id": comp_id,
            "audio_url": audio_2,
            "submission_url": audio_2,
            "files": {
                "audio_upload": audio_2,
            },
        },
    ]

    reg1_oid = ObjectId()
    comp_regs = [
        {
            "_id": reg1_oid,
            "competition_id": comp_id,
            "user_email": "alice@test.com",
            "audio_url": audio_1,
            "submission_url": audio_1,
        }
    ]
    legacy_regs = [
        {
            "_id": ObjectId(),
            "activity_id": comp_id,
            "user_email": "carol@test.com",
        }
    ]

    comp_col = MagicMock()
    comp_col.find_one = AsyncMock(return_value=comp_doc)
    comp_col.update_one = AsyncMock()

    sub_col = MagicMock()
    sub_col.find = MagicMock(return_value=_Cursor(subs))
    sub_col.update_one = AsyncMock()
    sub_col.delete_many = AsyncMock()
    sub_col.delete_one = AsyncMock()

    comp_reg_col = MagicMock()
    comp_reg_col.find = MagicMock(return_value=_Cursor(comp_regs))
    comp_reg_col.update_one = AsyncMock()
    comp_reg_col.delete_many = AsyncMock()
    comp_reg_col.delete_one = AsyncMock()

    reg_col = MagicMock()
    reg_col.find = MagicMock(return_value=_Cursor(legacy_regs))
    reg_col.update_one = AsyncMock()

    deleted_urls = []

    def _fake_delete(url: str) -> bool:
        deleted_urls.append(url)
        return True

    with (
        patch("app.api.routes.admin_competitions.competition_collection", comp_col),
        patch("app.api.routes.admin_competitions.competition_submission_collection", sub_col),
        patch("app.api.routes.admin_competitions.competition_registration_collection", comp_reg_col),
        patch("app.api.routes.admin_competitions.registration_collection", reg_col),
        patch("app.api.routes.admin_competitions.delete_cloudinary_asset_by_url", side_effect=_fake_delete),
        patch("app.api.routes.admin_competitions._invalidate_comp_public_caches") as mock_inval,
        patch("app.api.routes.admin_competitions.log_admin_action", new=AsyncMock()) as mock_audit,
        patch("app.api.routes.admin_competitions.ws_manager.broadcast_to_competition", new=AsyncMock()) as mock_ws,
    ):
        res = await admin_delete_all_competition_music(
            comp_id=comp_id,
            admin={"email": "admin@upgradetalentsindia.in"},
        )

    assert res["success"] is True
    assert res["cleared_submissions"] == 2
    assert res["cleared_registrations"] == 1
    assert res["stage_cleared"] is True
    assert res["audio_urls_found"] == 2
    assert res["deleted_audio_files"] == 2

    # Never delete users/registrations/submissions
    sub_col.delete_many.assert_not_called()
    sub_col.delete_one.assert_not_called()
    comp_reg_col.delete_many.assert_not_called()
    comp_reg_col.delete_one.assert_not_called()
    reg_col.update_one.assert_not_called()

    # Sub 1 preserved its video link in files and promoted it to submission_url
    sub1_call = sub_col.update_one.call_args_list[0]
    assert sub1_call.args[0] == {"_id": sub1_oid}
    assert sub1_call.args[1]["$set"]["files"] == {"performance_video": video_link}
    assert sub1_call.args[1]["$set"]["submission_url"] == video_link
    assert "audio_url" in sub1_call.args[1]["$unset"]

    # Sub 2 cleared audio fields only
    sub2_call = sub_col.update_one.call_args_list[1]
    assert sub2_call.args[0] == {"_id": sub2_oid}
    assert sub2_call.args[1]["$set"]["files"] == {}
    assert "audio_url" in sub2_call.args[1]["$unset"]
    assert "submission_url" in sub2_call.args[1]["$unset"]

    # Stage performer & lineup stripped audio cleanly while keeping video_link fallback
    comp_col.update_one.assert_called_once()
    stage_payload = comp_col.update_one.call_args.args[1]["$set"]["live_stage"]
    assert "audio_url" not in stage_payload["current_performer"]
    assert "submission_url" not in stage_payload["current_performer"]
    assert stage_payload["lineup"][0]["submission_url"] == video_link
    assert stage_payload["lineup"][0]["media_type"] == "video"

    assert set(deleted_urls) == {audio_1, audio_2}
    mock_inval.assert_called_once_with(comp_id)
    mock_audit.assert_called_once()
    mock_ws.assert_called_once()
