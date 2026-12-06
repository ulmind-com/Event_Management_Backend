import pytest
from bson import ObjectId
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.competition_round_service import CompetitionRoundService


class _Cursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, *args, **kwargs):
        return self

    async def to_list(self, length=None):
        return list(self._docs[:length] if length is not None else self._docs)


@pytest.mark.asyncio
async def test_judge_round_leaderboard_enriches_judge_names_and_category_rankings():
    comp_oid = ObjectId()
    comp_id = str(comp_oid)
    comp_doc = {
        "_id": comp_oid,
        "title": "Nrityashastra",
        "current_round": 1,
        "judge_scoring_enabled": True,
        "judge_score_weight": 100.0,
        "judging_criteria": [{"name": "Technique", "max_score": 50}, {"name": "Expression", "max_score": 50}],
        "categories": [{"name": "Junior"}, {"name": "Sub-Junior"}, {"name": "Group"}],
    }

    regs = [
        {"_id": ObjectId(), "competition_id": comp_id, "user_email": "jr1@test.com", "user_name": "Ananya", "category": "Junior", "is_present": True},
        {"_id": ObjectId(), "competition_id": comp_id, "user_email": "jr2@test.com", "user_name": "Riya", "category": "Junior", "is_present": True},
        {"_id": ObjectId(), "competition_id": comp_id, "user_email": "sub1@test.com", "user_name": "Mini", "category": "Sub-Junior", "is_present": True},
        {"_id": ObjectId(), "competition_id": comp_id, "user_email": "grp1@test.com", "user_name": "Nritya Crew", "category": "Group", "is_present": True},
    ]

    users = [
        {"email": "jr1@test.com", "full_name": "Ananya Das"},
        {"email": "jr2@test.com", "full_name": "Riya Roy"},
        {"email": "sub1@test.com", "full_name": "Mini Sen"},
        {"email": "grp1@test.com", "full_name": "Nritya Crew"},
        {"email": "judge_a@test.com", "full_name": "Maestro Vikram"},
        {"email": "judge_b@test.com", "full_name": "Guru Meera"},
    ]

    scores = [
        {"competition_id": comp_id, "participant_id": "jr1@test.com", "judge_email": "judge_a@test.com", "total_score": 92.0, "scores": {"Technique": 46, "Expression": 46}, "comments": "Brilliant"},
        {"competition_id": comp_id, "participant_id": "jr1@test.com", "judge_email": "judge_b@test.com", "total_score": 88.0, "scores": {"Technique": 44, "Expression": 44}, "comments": "Clean"},
        {"competition_id": comp_id, "participant_id": "jr2@test.com", "judge_email": "judge_a@test.com", "total_score": 80.0, "scores": {"Technique": 40, "Expression": 40}},
        {"competition_id": comp_id, "participant_id": "sub1@test.com", "judge_email": "judge_b@test.com", "total_score": 95.0, "scores": {"Technique": 48, "Expression": 47}},
        {"competition_id": comp_id, "participant_id": "grp1@test.com", "judge_email": "judge_a@test.com", "total_score": 91.0, "scores": {"Technique": 46, "Expression": 45}},
    ]

    mock_comp_col = MagicMock()
    mock_comp_col.find_one = AsyncMock(return_value=comp_doc)
    mock_reg_col = MagicMock()
    mock_reg_col.find = MagicMock(return_value=_Cursor(regs))
    mock_sub_col = MagicMock()
    mock_sub_col.find = MagicMock(return_value=_Cursor([]))
    mock_user_col = MagicMock()
    mock_user_col.find = MagicMock(side_effect=lambda q, *a, **kw: _Cursor([
        u for u in users if u["email"] in (q.get("email", {}).get("$in", []) or [])
    ]))
    mock_score_col = MagicMock()
    mock_score_col.find = MagicMock(return_value=_Cursor(scores))
    mock_vote_col = MagicMock()
    mock_vote_col.find = MagicMock(return_value=_Cursor([]))

    with (
        patch("app.services.competition_round_service.competition_collection", mock_comp_col),
        patch("app.services.competition_round_service.competition_registration_collection", mock_reg_col),
        patch("app.services.competition_round_service.competition_submission_collection", mock_sub_col),
        patch("app.services.competition_round_service.user_collection", mock_user_col),
        patch("app.services.competition_round_service.judge_score_collection", mock_score_col),
        patch("app.services.competition_round_service.audience_vote_collection", mock_vote_col),
    ):
        res = await CompetitionRoundService.get_round_leaderboard(comp_id, round_number=1, public_view=False)

    assert res["categories"] == ["Junior", "Sub-Junior", "Group"]
    jr_board = res["category_leaderboards"]["Junior"]
    assert len(jr_board) == 2
    assert jr_board[0]["name"] == "Ananya"
    assert jr_board[0]["category_rank"] == 1
    assert jr_board[1]["category_rank"] == 2

    ananya_judges = {j["judge_name"]: j["total_score"] for j in jr_board[0]["judge_details"]}
    assert ananya_judges == {"Maestro Vikram": 92.0, "Guru Meera": 88.0}
