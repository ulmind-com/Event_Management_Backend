from bson import ObjectId
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient

from app.main import app
from app.api.deps import get_current_user


def test_judge_submit_score_for_registered_participant_without_uploaded_media():
    comp_oid = ObjectId()
    reg_oid = ObjectId()
    created_sub_oid = ObjectId()
    comp_id = str(comp_oid)
    reg_id = str(reg_oid)

    comp_doc = {
        "_id": comp_oid,
        "title": "Nrityashastra",
        "judge_scoring_enabled": True,
        "judging_status": "OPEN",
        "current_round": 1,
        "judging_criteria": [{"name": "Skill & Technique", "max_score": 25, "weight": 1.0}],
    }
    reg_doc = {
        "_id": reg_oid,
        "competition_id": comp_id,
        "user_email": "pragjeecktas345@gmail.com",
        "user_name": "PR CREW",
        "category": "Group",
    }

    mock_sub_col = MagicMock()
    mock_sub_col.find_one = AsyncMock(side_effect=[None, None])
    insert_res = MagicMock()
    insert_res.inserted_id = created_sub_oid
    mock_sub_col.insert_one = AsyncMock(return_value=insert_res)
    mock_sub_col.update_one = AsyncMock()

    mock_reg_col = MagicMock()
    mock_reg_col.find_one = AsyncMock(return_value=reg_doc)
    mock_reg_col.update_one = AsyncMock()

    mock_comp_col = MagicMock()
    mock_comp_col.find_one = AsyncMock(return_value=comp_doc)

    mock_assign_col = MagicMock()
    mock_assign_col.find_one = AsyncMock(return_value={"judge_email": "sonapraja2000@gmail.com", "competition_id": comp_id})

    mock_sess_col = MagicMock()
    mock_sess_col.find_one = AsyncMock(return_value=None)

    mock_coi_col = MagicMock()
    mock_coi_col.find_one = AsyncMock(return_value=None)

    mock_score_col = MagicMock()
    mock_score_col.find_one = AsyncMock(return_value=None)
    mock_score_col.update_one = AsyncMock()

    mock_draft_col = MagicMock()
    mock_draft_col.delete_many = AsyncMock()

    app.dependency_overrides[get_current_user] = lambda: {"email": "sonapraja2000@gmail.com", "role": "JUDGE"}
    try:
        with (
            patch("app.api.routes.judge_competitions.competition_submission_collection", mock_sub_col),
            patch("app.api.routes.judge_competitions.competition_registration_collection", mock_reg_col),
            patch("app.api.routes.judge_competitions.competition_collection", mock_comp_col),
            patch("app.api.routes.judge_competitions.judge_assignment_collection", mock_assign_col),
            patch("app.api.routes.judge_competitions.judging_session_collection", mock_sess_col),
            patch("app.api.routes.judge_competitions.coi_skip_collection", mock_coi_col),
            patch("app.api.routes.judge_competitions.judge_score_collection", mock_score_col),
            patch("app.api.routes.judge_competitions.draft_score_collection", mock_draft_col),
            patch("app.api.routes.judge_competitions.CompetitionRoundService.get_round_leaderboard", new=AsyncMock(return_value={})),
            patch("app.api.routes.judge_competitions.ws_manager.broadcast_to_competition", new=AsyncMock()),
        ):
            client = TestClient(app)
            resp = client.post(
                f"/api/judge/submissions/{reg_id}/scores",
                json={"scores": {"Skill & Technique": 22}, "comments": "Great crew sync"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["total_score"] == 22.0
        assert data["participant_id"] == "pragjeecktas345@gmail.com"
        mock_sub_col.insert_one.assert_awaited_once()
        mock_reg_col.update_one.assert_awaited_once()
        mock_score_col.update_one.assert_awaited_once()
        mock_draft_col.delete_many.assert_awaited_once()
    finally:
        app.dependency_overrides.clear()
