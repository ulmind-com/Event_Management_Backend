from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from bson import ObjectId

from app.api.routes.public_competitions import _calc_provisional_leaderboard, _paginate_leaderboard_payload


def test_paginate_leaderboard_payload_slices_and_strips_categories():
    full = {
        "is_published": True,
        "score_visible_for_public": True,
        "categories": ["Junior", "Senior"],
        "leaderboard": [{"rank": i + 1, "name": f"Dancer {i + 1}"} for i in range(5)],
        "category_leaderboards": {
            "Junior": [{"rank": 1, "name": "Dancer 1"}],
            "Senior": [{"rank": 1, "name": "Dancer 2"}],
        },
    }

    p1 = _paginate_leaderboard_payload(full, skip=0, limit=2, include_categories=False)
    assert len(p1["leaderboard"]) == 2
    assert p1["leaderboard"][0]["rank"] == 1
    assert p1["total"] == 5
    assert p1["skip"] == 0
    assert p1["limit"] == 2
    assert p1["has_more"] is True
    assert p1["category_leaderboards"] == {}
    assert p1["categories"] == ["Junior", "Senior"]

    p2 = _paginate_leaderboard_payload(full, skip=4, limit=2, include_categories=True)
    assert len(p2["leaderboard"]) == 1
    assert p2["leaderboard"][0]["rank"] == 5
    assert p2["has_more"] is False
    assert "Junior" in p2["category_leaderboards"]

    # Ensure original cached dict was never mutated
    assert len(full["leaderboard"]) == 5
    assert "Junior" in full["category_leaderboards"]


class _Cursor:
    def __init__(self, docs):
        self._docs = docs

    async def to_list(self, length=None):
        return list(self._docs)


@pytest.mark.asyncio
async def test_calc_provisional_leaderboard_uses_batch_queries_not_n_plus_one():
    comp_oid = ObjectId()
    comp_id = str(comp_oid)
    sub1_id = str(ObjectId())
    sub2_id = str(ObjectId())

    comp_doc = {
        "_id": comp_oid,
        "title": "Batch Test Comp",
        "is_published": True,
        "score_visible_for_public": True,
        "audience_voting_enabled": True,
        "judge_scoring_enabled": True,
        "voting_status": "OPEN",
        "judging_criteria": [{"name": "Technique", "max_score": 100}],
        "categories": [{"name": "Solo"}],
    }

    comp_col = MagicMock()
    comp_col.find_one = AsyncMock(return_value=comp_doc)

    sub_col = MagicMock()
    sub_col.find = MagicMock(return_value=_Cursor([
        {"_id": ObjectId(sub1_id), "competition_id": comp_id, "user_email": "a@test.com", "name": "Alice", "category": "Solo"},
        {"_id": ObjectId(sub2_id), "competition_id": comp_id, "user_email": "b@test.com", "name": "Bob", "category": "Solo"},
    ]))

    reg_col = MagicMock()
    reg_col.find = MagicMock(return_value=_Cursor([]))

    lb_col = MagicMock()
    lb_col.find = MagicMock(return_value=_Cursor([]))

    vote_col = MagicMock()
    vote_col.find = MagicMock(return_value=_Cursor([
        {"participant_id": "a@test.com", "voting_power": 10},
        {"participant_id": sub1_id, "voting_power": 5},
        {"participant_id": "b@test.com", "voting_power": 4},
    ]))

    score_col = MagicMock()
    score_col.find = MagicMock(return_value=_Cursor([
        {"competition_id": comp_id, "submission_id": sub1_id, "total_score": 90.0},
        {"competition_id": comp_id, "participant_id": "b@test.com", "total_score": 80.0},
    ]))

    usr_col = MagicMock()
    usr_col.find = MagicMock(return_value=_Cursor([
        {"email": "a@test.com", "full_name": "Alice Pro", "is_verified": True},
        {"email": "b@test.com", "full_name": "Bob Pro", "is_verified": False},
    ]))

    with patch("app.api.routes.public_competitions.competition_collection", comp_col), \
         patch("app.api.routes.public_competitions.competition_submission_collection", sub_col, create=True), \
         patch("app.api.routes.public_competitions.competition_registration_collection", reg_col, create=True), \
         patch("app.api.routes.public_competitions.audience_vote_collection", vote_col, create=True), \
         patch("app.core.database.competition_registration_collection", reg_col, create=True), \
         patch("app.core.database.leaderboard_result_collection", lb_col), \
         patch("app.core.database.judge_score_collection", score_col, create=True), \
         patch("app.core.database.user_collection", usr_col, create=True), \
         patch("app.api.routes.public_competitions.leaderboard_result_collection", lb_col):
        res = await _calc_provisional_leaderboard(comp_id)

    # Batch verification: 1 find call each (not N per participant!)
    assert vote_col.find.call_count == 1
    assert score_col.find.call_count == 1
    assert usr_col.find.call_count == 1
    assert len(res["leaderboard"]) == 2
    assert res["leaderboard"][0]["name"] == "Alice Pro"
    assert res["leaderboard"][0]["audience_votes"] == 15
    assert res["leaderboard"][0]["judge_score"] == 90.0
    assert res["leaderboard"][1]["name"] == "Bob Pro"
    assert res["leaderboard"][1]["audience_votes"] == 4


def test_verify_mock_payment_blocked_in_live_production():
    from fastapi.testclient import TestClient
    from app.main import app
    from app.api.deps import get_current_user
    from app.core.config import settings

    app.dependency_overrides[get_current_user] = lambda: {"email": "u@test.com", "role": "USER"}
    orig_env = settings.SENTRY_ENVIRONMENT
    orig_key = settings.RAZORPAY_KEY_ID
    try:
        settings.SENTRY_ENVIRONMENT = "production"
        settings.RAZORPAY_KEY_ID = "rzp_live_dummy"
        client = TestClient(app)
        res = client.post(
            f"/api/payments/verify-mock/{ObjectId()}",
            json={"status": "success", "transaction_id": "tx_1"},
        )
        assert res.status_code == 403
    finally:
        settings.SENTRY_ENVIRONMENT = orig_env
        settings.RAZORPAY_KEY_ID = orig_key
        app.dependency_overrides.clear()


def test_all_paginated_routes_expose_skip_and_limit_params():
    from app.main import app

    schema = app.openapi()
    paths = schema.get("paths", {})
    expected_paginated = [
        "/api/v1/banners",
        "/api/v1/testimonials",
        "/api/v1/contest-promotions",
        "/api/v1/important-links",
        "/api/v1/competitions/{comp_id}/leaderboard",
        "/api/v1/competitions/{comp_id}/rounds/{round_number}/leaderboard",
        "/api/v1/competitions/{comp_id}/rounds/{round_number}/contestants",
        "/api/v1/competitions/{comp_id}/final-participants",
        "/api/v1/competitions/{comp_id}/contestants/{submission_id}/feedbacks",
        "/api/activities/events/by-category",
        "/api/activities/competitions/by-category",
        "/api/v1/competitions/by-category",
        "/api/bookings/my",
        "/api/bookings/my-tickets",
        "/api/rewards/certificates",
        "/api/rewards/coins",
        "/api/rewards/lots",
        "/api/admin/users/",
        "/api/admin/users/recycle-bin",
        "/api/admin/advanced-competitions/",
        "/api/admin/live-events",
        "/api/admin/banners",
        "/api/admin/testimonials",
        "/api/admin/tickets",
        "/api/admin/courses/",
        "/api/admin/workshops/",
        "/api/admin/competitions/{comp_id}/certificates",
        "/api/admin/volunteers/",
    ]
    for p in expected_paginated:
        assert p in paths, f"Missing route {p}"
        get_op = paths[p].get("get")
        assert get_op is not None, f"Missing GET on {p}"
        param_names = {pr["name"] for pr in get_op.get("parameters", [])}
        assert "skip" in param_names and "limit" in param_names, f"{p} missing skip/limit: {param_names}"
