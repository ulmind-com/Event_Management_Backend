import pytest
from bson import ObjectId
from unittest.mock import AsyncMock, MagicMock, patch
from fastapi.testclient import TestClient

from app.main import app
from app.core.cache import FastCache
from app.core.admin_auth import get_current_admin
from app.api.routes.judge_competitions import get_current_judge
from app.services.competition_round_service import (
    CompetitionRoundService,
    is_public_leaderboard_enabled,
)


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, *args, **kwargs):
        return self

    def skip(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    async def to_list(self, length=None):
        return list(self._docs[:length] if length is not None else self._docs)


def test_is_public_leaderboard_enabled_respects_explicit_false():
    assert is_public_leaderboard_enabled(None) is False
    assert is_public_leaderboard_enabled({}) is False
    assert is_public_leaderboard_enabled(
        {
            "score_visible_for_public": False,
            "results_published": True,
            "result_status": "PUBLISHED",
        }
    ) is False
    assert is_public_leaderboard_enabled(
        {
            "score_visible_for_public": True,
            "results_published": False,
            "result_status": "PENDING",
        }
    ) is True
    assert is_public_leaderboard_enabled({"results_published": True}) is True
    assert is_public_leaderboard_enabled({"result_status": "PUBLISHED"}) is True


@pytest.mark.asyncio
async def test_public_endpoints_and_round_service_hide_scores_when_toggle_off():
    comp_oid = ObjectId()
    comp_id = str(comp_oid)
    comp_doc = {
        "_id": comp_oid,
        "title": "Nrityashastra Season 2",
        "score_visible_for_public": False,
        "results_published": False,
        "result_status": "PENDING",
        "judge_scoring_enabled": True,
        "audience_voting_enabled": False,
        "categories": [{"name": "Solo"}, {"name": "Group"}],
        "rounds": [{"round_number": 1, "name": "Auditions", "status": "ACTIVE"}],
        "current_round": 1,
    }

    reg_doc = {
        "_id": ObjectId(),
        "competition_id": comp_id,
        "user_email": "performer@example.com",
        "user_name": "Aarav Sharma",
        "category": "Solo",
        "qualified_rounds": [1],
        "is_present": True,
        "attendance_status": "PRESENT",
    }
    score_doc = {
        "_id": ObjectId(),
        "competition_id": comp_id,
        "participant_id": "performer@example.com",
        "submission_id": str(ObjectId()),
        "total_score": 92.5,
        "round_number": 1,
        "judge_email": "judge@example.com",
    }

    mock_comp_col = MagicMock()
    mock_comp_col.find_one = AsyncMock(return_value=comp_doc)
    mock_reg_col = MagicMock()
    mock_reg_col.find = MagicMock(return_value=_FakeCursor([reg_doc]))
    mock_sub_col = MagicMock()
    mock_sub_col.find = MagicMock(return_value=_FakeCursor([]))
    mock_score_col = MagicMock()
    mock_score_col.find = MagicMock(return_value=_FakeCursor([score_doc]))
    mock_vote_col = MagicMock()
    mock_vote_col.find = MagicMock(return_value=_FakeCursor([]))
    mock_user_col = MagicMock()
    mock_user_col.find = MagicMock(return_value=_FakeCursor([]))

    FastCache.clear()

    with patch("app.services.competition_round_service.competition_collection", mock_comp_col), \
         patch("app.services.competition_round_service.competition_registration_collection", mock_reg_col), \
         patch("app.services.competition_round_service.competition_submission_collection", mock_sub_col), \
         patch("app.services.competition_round_service.judge_score_collection", mock_score_col), \
         patch("app.services.competition_round_service.audience_vote_collection", mock_vote_col), \
         patch("app.services.competition_round_service.user_collection", mock_user_col):

        # Admin/Judge view MUST still see full ranked scores when toggle is OFF
        admin_res = await CompetitionRoundService.get_round_leaderboard(comp_id, round_number=1, public_view=False)
        assert admin_res["score_visible_for_public"] is False
        assert len(admin_res["leaderboard"]) == 1
        assert admin_res["leaderboard"][0]["user_email"] == "performer@example.com"

        # Public view MUST redact leaderboard and category_leaderboards when toggle is OFF
        public_res = await CompetitionRoundService.get_round_leaderboard(comp_id, round_number=1, public_view=True)
        assert public_res["score_visible_for_public"] is False
        assert public_res["is_published"] is False
        assert public_res["leaderboard"] == []
        assert public_res["category_leaderboards"] == {}


def test_public_http_leaderboard_toggle_and_cache_invalidation():
    comp_oid = ObjectId()
    comp_id = str(comp_oid)
    state = {
        "comp": {
            "_id": comp_oid,
            "title": "Nrityashastra Finals",
            "score_visible_for_public": False,
            "results_published": True,  # Simulate stale legacy flag
            "result_status": "PUBLISHED",
            "categories": [{"name": "Solo"}],
            "ranking_mode": "JUDGES_SCORE_ONLY",
        }
    }

    async def fake_find_one(query, *args, **kwargs):
        return dict(state["comp"])

    async def fake_update_one(query, update, *args, **kwargs):
        if "$set" in update:
            state["comp"].update(update["$set"])
        res = MagicMock()
        res.matched_count = 1
        return res

    mock_comp_col = MagicMock()
    mock_comp_col.find_one = AsyncMock(side_effect=fake_find_one)
    mock_comp_col.update_one = AsyncMock(side_effect=fake_update_one)

    FastCache.clear()
    # Seed stale cached public leaderboard entry to ensure toggle_public_scores clears it
    FastCache.set(f"pub_lb_{comp_id}__", {"score_visible_for_public": True, "leaderboard": [{"rank": 1}]}, 60)

    app.dependency_overrides[get_current_admin] = lambda: {"email": "admin@uti.com", "role": "SUPER_ADMIN"}
    try:
        with patch("app.api.routes.admin_competitions.competition_collection", mock_comp_col), \
             patch("app.api.routes.public_competitions.competition_collection", mock_comp_col), \
             patch("app.core.websocket.ws_manager.broadcast_to_competition", new=AsyncMock()):
            client = TestClient(app)

            # Toggle OFF explicitly clears FastCache immediately
            t_off = client.patch(f"/api/admin/advanced-competitions/{comp_id}/toggle-public-scores?enabled=false")
            assert t_off.status_code == 200
            assert t_off.json()["score_visible_for_public"] is False
            assert FastCache.get(f"pub_lb_{comp_id}__") is None

            # Public leaderboard must stay empty despite stale DB fields before toggle
            r_lb = client.get(f"/api/public/competitions/{comp_id}/leaderboard")
            assert r_lb.status_code == 200
            body = r_lb.json()
            assert body["score_visible_for_public"] is False
            assert body["is_published"] is False
            assert body["leaderboard"] == []
            assert body["category_leaderboards"] == {}

            # Public results must return 403 while OFF
            r_res = client.get(f"/api/public/competitions/{comp_id}/results")
            assert r_res.status_code == 403
    finally:
        app.dependency_overrides.clear()
        FastCache.clear()


def test_judge_score_ws_broadcast_does_not_leak_leaderboard_when_private():
    comp_oid = ObjectId()
    comp_id = str(comp_oid)
    sub_oid = ObjectId()

    mock_sub_col = MagicMock()
    mock_sub_col.find_one = AsyncMock(
        return_value={
            "_id": sub_oid,
            "competition_id": comp_id,
            "user_email": "dancer@example.com",
            "status": "APPROVED",
        }
    )
    mock_sub_col.update_one = AsyncMock()
    mock_comp_col = MagicMock()
    mock_comp_col.find_one = AsyncMock(
        return_value={
            "_id": comp_oid,
            "judging_status": "OPEN",
            "judge_scoring_enabled": True,
            "judging_criteria": [{"name": "Technique", "max_score": 100, "weight": 1.0}],
            "score_visible_for_public": False,
        }
    )
    mock_sess_col = MagicMock()
    mock_sess_col.find_one = AsyncMock(return_value=None)
    mock_score_col = MagicMock()
    mock_score_col.find_one = AsyncMock(return_value=None)
    mock_score_col.update_one = AsyncMock()
    mock_draft_col = MagicMock()
    mock_draft_col.delete_one = AsyncMock()
    mock_coi_col = MagicMock()
    mock_coi_col.find_one = AsyncMock(return_value=None)

    broadcast_spy = AsyncMock()
    round_lb_mock = AsyncMock(
        return_value={
            "score_visible_for_public": False,
            "is_published": False,
            "leaderboard": [{"rank": 1, "user_email": "dancer@example.com", "final_score": 95}],
            "category_leaderboards": {"Solo": [{"rank": 1}]},
        }
    )

    app.dependency_overrides[get_current_judge] = lambda: {"email": "judge@example.com", "role": "JUDGE"}
    try:
        with patch("app.api.routes.judge_competitions.verify_judge_assignment", new=AsyncMock()), \
             patch("app.api.routes.judge_competitions.competition_submission_collection", mock_sub_col), \
             patch("app.api.routes.judge_competitions.competition_collection", mock_comp_col), \
             patch("app.api.routes.judge_competitions.judging_session_collection", mock_sess_col), \
             patch("app.api.routes.judge_competitions.judge_score_collection", mock_score_col), \
             patch("app.api.routes.judge_competitions.draft_score_collection", mock_draft_col), \
             patch("app.api.routes.judge_competitions.coi_skip_collection", mock_coi_col), \
             patch("app.services.competition_round_service.CompetitionRoundService.get_round_leaderboard", round_lb_mock), \
             patch("app.api.routes.judge_competitions.ws_manager.broadcast_to_competition", broadcast_spy):
            client = TestClient(app)
            resp = client.post(
                f"/api/judge/submissions/{sub_oid}/scores",
                json={"scores": {"Technique": 95}, "comments": "Great", "round_number": 1},
            )
            assert resp.status_code == 200
            broadcast_spy.assert_awaited_once()
            payload = broadcast_spy.await_args.args[1]
            assert payload["score_visible_for_public"] is False
            assert payload["leaderboard"] == []
            assert payload["category_leaderboards"] == {}
            assert payload["total_score"] is None
    finally:
        app.dependency_overrides.clear()
