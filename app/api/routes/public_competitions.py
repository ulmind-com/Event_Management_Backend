import asyncio
import re
from fastapi import APIRouter, HTTPException, Depends, Query, Header
from typing import Optional, List, Dict, Any
from bson import ObjectId
from app.core.cache import FastCache
from app.core.security import decode_token
from app.core.database import (
    judge_feedback_collection,
    competition_collection,
    leaderboard_result_collection,
    user_collection,
)
from app.services.competition_stage_service import CompetitionStageService
from app.services.competition_lifecycle import (
    dedupe_id_variants,
    ci_email_eq as _ci_email_eq,
    ci_email_in_query as _ci_email_in_query,
    evaluate_voting_window,
)
from app.services.competition_round_service import (
    CompetitionRoundService,
    is_public_leaderboard_enabled,
)


async def _get_optional_voter_email(authorization: Optional[str]) -> Optional[str]:
    """Safely extracts authenticated user email from Bearer header without failing public callers."""
    if not authorization or not isinstance(authorization, str):
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    payload = decode_token(parts[1].strip())
    if not payload or not payload.get("sub"):
        return None
    return str(payload["sub"]).strip().lower()


def _extract_pub_submission_media(sub: Optional[dict]) -> tuple[List[str], str]:
    """Extracts ordered media/image URLs and primary URL from a submission document."""
    meta = CompetitionStageService._extract_submission_media(sub)
    urls = list(meta.get("all_urls") or [])
    return urls, (urls[0] if urls else "")

router = APIRouter()

@router.get("/competitions/{comp_id}/live-stage")
@router.get("/competitions/{comp_id}/current-performer")
async def get_public_competition_live_stage(comp_id: str):
    """
    Public API: Returns the current live stage performance status for a competition.
    Visible to all audiences, competitors, judges, and viewers in real-time.
    """
    async def _f():
        return await CompetitionStageService.get_public_stage_status(comp_id)
    return await FastCache.cached_or_fetch(f"pub_live_stage_{comp_id}", 3, _f)


@router.get("/competitions/{comp_id}/final-participants")
@router.get("/competitions/{comp_id}/attendance-list")
async def get_public_final_present_participants(
    comp_id: str,
    category: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: Optional[int] = Query(None, ge=1, le=500),
):
    """
    Public & User API: Returns the official final lineup of PRESENT participants for an offline competition.
    Shows the confirmed contestants who are attending the venue and performing on stage.
    """
    async def _fetch():
        c_str = str(comp_id).strip()
        comp = None
        if ObjectId.is_valid(c_str):
            comp = await competition_collection.find_one({"_id": ObjectId(c_str)})
        if not comp:
            comp = await competition_collection.find_one({"$or": [{"_id": c_str}, {"id": c_str}]})
        if not comp:
            raise HTTPException(status_code=404, detail="Competition not found")

        comp_matches = [c_str]
        if ObjectId.is_valid(c_str):
            comp_matches.append(ObjectId(c_str))
        if comp.get("_id"):
            comp_matches.append(comp["_id"])
            comp_matches.append(str(comp["_id"]))
        comp_matches = dedupe_id_variants(comp_matches)

        # Fetch registrations
        all_regs = await competition_registration_collection.find({
            "competition_id": {"$in": comp_matches}
        }).sort([("stage_order", 1), ("registered_at", 1)]).to_list(length=2000)

        if not all_regs:
            from app.core.database import registration_collection
            all_regs = await registration_collection.find({
                "$or": [
                    {"activity_id": {"$in": comp_matches}},
                    {"competition_id": {"$in": comp_matches}}
                ]
            }).sort([("created_at", 1)]).to_list(length=2000)

        # Filter strictly to PRESENT participants
        present_regs = [
            r for r in all_regs
            if r.get("is_present") or r.get("attendance_status") == "PRESENT"
        ]

        # Category filter if provided
        if category and category.strip():
            c_clean = category.strip().lower()
            present_regs = [
                r for r in present_regs
                if (r.get("category") or comp.get("category") or "General").strip().lower() == c_clean
            ]

        # Sort present_regs chronologically by attended_at (first to attend is first in the list)
        def _parse_ts(val: Any) -> float:
            if not val:
                return float('inf')
            if isinstance(val, (int, float)):
                return float(val)
            if isinstance(val, str):
                try:
                    val = datetime.fromisoformat(val.replace("Z", "+00:00"))
                except Exception:
                    return float('inf')
            if hasattr(val, "timestamp"):
                try:
                    return val.timestamp()
                except Exception:
                    return float('inf')
            return float('inf')

        present_regs.sort(key=lambda r: (
            _parse_ts(r.get("attended_at")),
            r.get("stage_order") if (r.get("stage_order") and r.get("stage_order") > 0) else float('inf'),
            _parse_ts(r.get("registered_at") or r.get("created_at"))
        ))

        from app.core.database import user_collection
        emails = list({(r.get("user_email") or r.get("email") or "").strip().lower() for r in present_regs if (r.get("user_email") or r.get("email"))})
        users_map = {}
        if emails:
            usrs = await user_collection.find(
                _ci_email_in_query(emails),
                {"email": 1, "full_name": 1, "name": 1, "profile_photo": 1, "avatar": 1},
            ).to_list(length=len(emails) * 2)
            users_map = {(u.get("email") or "").strip().lower(): u for u in usrs}

        live_stage = comp.get("live_stage") or {}
        curr_performer = live_stage.get("current_performer") or {}
        curr_email = (curr_performer.get("user_email") or "").strip().lower()

        final_list = []
        for idx, r in enumerate(present_regs):
            em = (r.get("user_email") or r.get("email") or "").strip().lower()
            usr = users_map.get(em, {})

            name = (
                r.get("user_name")
                or usr.get("full_name")
                or usr.get("name")
                or r.get("participant_name")
                or (em.split("@")[0].title() if em else f"Participant #{idx+1}")
            )
            photo = usr.get("profile_photo") or usr.get("avatar") or r.get("profile_photo") or ""
            is_v = bool(
                usr.get("is_verified")
                or usr.get("is_id_verified")
                or usr.get("is_govt_id_verified")
                or usr.get("verified_badge")
                or usr.get("verified_tick")
                or usr.get("kyc_status") == "VERIFIED"
            )

            stage_stat = r.get("stage_status", "NOT_STARTED")
            is_on_stage = bool(curr_email and em == curr_email)
            if is_on_stage:
                stage_stat = "ON_STAGE"

            final_list.append({
                "registration_id": str(r["_id"]),
                "registration_reference": r.get("registration_reference") or f"CRG-{str(r['_id'])[:8]}",
                "participant_name": name,
                "user_name": name,
                "user_email": em,
                "user_photo": photo,
                "avatar": photo,
                "category": r.get("category") or comp.get("category") or "General",
                "stage_order": idx + 1,
                "stage_status": stage_stat,
                "is_current_performer": is_on_stage,
                "is_present": True,
                "attendance_status": "PRESENT",
                "attended_at": r.get("attended_at"),
                "is_verified": is_v,
                "verified_badge": is_v,
                "verified_tick": is_v
            })

        return {
            "competition_id": c_str,
            "competition_title": comp.get("title", "Competition"),
            "is_offline": bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE"),
            "venue": comp.get("venue"),
            "total_registered": len(all_regs),
            "present_count": len(final_list),
            "category": category,
            "final_participants": final_list,
            "final_present_list": final_list
        }

    res = await FastCache.cached_or_fetch(f"pub_final_parts_{comp_id}_{category or ''}", 6, _fetch)
    if limit is None and skip == 0:
        return res
    out = dict(res)
    full_list = list(res.get("final_participants") or [])
    total = len(full_list)
    sliced = full_list[skip : skip + limit] if limit is not None else full_list[skip:]
    out["final_participants"] = sliced
    out["final_present_list"] = sliced
    out["total"] = total
    out["skip"] = skip
    out["limit"] = limit
    out["has_more"] = (skip + len(sliced)) < total
    return out


@router.get("/competitions/{comp_id}/results")
async def public_results(comp_id: str, category: Optional[str] = Query(None)):
    """Public API: Returns official leaderboard ONLY if results are published or public scores are enabled."""
    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"_id": comp_id})
    if not comp:
        comp = await competition_collection.find_one({"id": comp_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    is_pub = is_public_leaderboard_enabled(comp)
    if not is_pub:
        raise HTTPException(status_code=403, detail="Results have not been published yet.")
        
    from app.core.database import db
    result_snapshots_collection = db["result_snapshots"]
    snapshot = await result_snapshots_collection.find_one(
        {
            "$or": [{"competition_id": comp_id}, {"competition_id": str(comp["_id"])}],
            "is_published": True,
        },
        sort=[("calculated_at", -1)],
    )
    
    if not snapshot:
        # Fall back to live multi-round / championship final ranking calculation
        curr_r = int(comp.get("current_round") or 1)
        total_r = len(comp.get("rounds") or [])
        target_r = total_r if total_r > 0 else curr_r
        lb_res = await CompetitionRoundService.get_round_leaderboard(comp_id, round_number=target_r, category=category, public_view=True)
        return {
            "_id": f"official_{comp_id}",
            "competition_id": comp_id,
            "is_published": True,
            "calculated_at": datetime.now(timezone.utc).isoformat(),
            "category": category,
            "categories": lb_res.get("categories", []),
            "category_leaderboards": lb_res.get("category_leaderboards", {}),
            "leaderboard": lb_res.get("leaderboard", []),
            "rounds": lb_res.get("rounds", []),
            "current_round": target_r
        }
        
    snapshot["_id"] = str(snapshot["_id"])
    cat_lbs = snapshot.get("category_leaderboards") or {}
    all_cats = snapshot.get("categories") or list(cat_lbs.keys()) or [c.get("name") for c in comp.get("categories", []) if isinstance(c, dict) and c.get("name")]
    snapshot["categories"] = all_cats
    snapshot["category_leaderboards"] = cat_lbs
    if category and category.strip():
        c_clean = category.strip()
        if c_clean in cat_lbs:
            snapshot["leaderboard"] = cat_lbs[c_clean]
        else:
            snapshot["leaderboard"] = [
                x for x in snapshot.get("leaderboard", [])
                if (x.get("category") or "").strip().lower() == c_clean.lower()
            ]
        snapshot["category"] = c_clean
    snapshot["winners"] = snapshot.get("winners") or snapshot.get("leaderboard", [])[:3]
    return snapshot


@router.get("/competitions/{comp_id}/winners")
async def public_winners(
    comp_id: str,
    top_n: int = Query(3, ge=1, le=50),
    category: Optional[str] = Query(None),
):
    """Public API: Returns published winners (ranked strictly by votes if judging is OFF, or combined score)."""
    res = await public_results(comp_id=comp_id, category=category)
    lb = res.get("leaderboard", [])
    return {
        "competition_id": str(res.get("competition_id") or comp_id),
        "is_published": True,
        "ranking_mode": res.get("ranking_mode", "AUDIENCE_VOTING_ONLY"),
        "category": category,
        "winners": lb[:top_n],
        "total_ranked": len(lb),
    }


@router.get("/competitions/{comp_id}/submissions")
@router.get("/competitions/{comp_id}/gallery")
@router.get("/competitions/{comp_id}/voting-entries")
@router.get("/competitions/{comp_id}/contestants")
async def get_public_competition_submissions(
    comp_id: str,
    category: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    sort_by: Optional[str] = Query("votes", description="Sort order: 'votes', 'recent', or 'name'"),
    round_number: Optional[int] = Query(None, ge=1, description="Round number to view (defaults to active competition round)."),
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    """
    Public Website Endpoint:
    Returns submitted artworks / pictures for a competition ONLY after admin publishes them,
    strictly scoped to the requested/active round so Round 1 photos never leak into Round 2+.
    For rounds > 1, only submissions belonging to qualified contestants for that round are shown.
    """
    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"$or": [{"_id": str(comp_id)}, {"id": str(comp_id)}]})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    is_comp_published = bool(
        comp.get("is_published") is True
        or str(comp.get("status", "")).strip().upper() == "PUBLISHED"
    )
    if not is_comp_published:
        raise HTTPException(status_code=404, detail="Competition is not published.")

    comp_id_str = str(comp["_id"])
    comp_match: List[Any] = [comp_id_str, str(comp_id)]
    if ObjectId.is_valid(comp_id_str):
        comp_match.append(ObjectId(comp_id_str))
    comp_match = list({(type(x).__name__, str(x)): x for x in comp_match}.values())

    rounds = CompetitionRoundService.normalize_competition_rounds(comp)
    curr_round = int(comp.get("current_round") or 1)
    target_round = int(round_number or curr_round)
    is_target_round_active = (target_round == curr_round)

    is_gallery_published = bool(
        comp.get("submissions_published")
        or comp.get("gallery_published")
        or comp.get("public_voting_gallery_enabled")
    )

    sub_and: List[Dict[str, Any]] = [
        {"competition_id": {"$in": comp_match}},
        {"status": {"$in": ["APPROVED", "SUBMITTED", "COMPLETED"]}},
        CompetitionRoundService.build_round_filter(target_round),
    ]
    if is_gallery_published:
        sub_and.append({"is_published_for_voting": {"$ne": False}})
    else:
        sub_and.append({"is_published_for_voting": True})

    qualified_emails: set[str] = set()
    if target_round > 1:
        qualified_emails = await CompetitionRoundService.get_qualified_emails_for_round(comp_match, target_round)

    if category and category.strip() and category.strip().upper() != "ALL":
        import re as _re
        sub_and.append({"category": {"$regex": f"^{_re.escape(category.strip())}$", "$options": "i"}})

    if target_round > 1 and not qualified_emails:
        visible_subs: List[dict] = []
    else:
        if target_round > 1:
            sub_and.append(_ci_email_in_query(list(qualified_emails), field="user_email"))
        visible_subs = await competition_submission_collection.find({"$and": sub_and}).sort("submitted_at", -1).to_list(length=5000)

    voter_email = await _get_optional_voter_email(authorization)
    voting_eval = evaluate_voting_window(comp)
    can_vote_round = bool(voting_eval["can_vote"] and is_target_round_active)
    can_user_vote = can_vote_round
    user_voted_targets: set[str] = set()
    user_paid_voted_targets: set[str] = set()

    if voter_email:
        # Participants of this competition cannot vote (case-insensitive email lookup)
        voter_has_sub = await competition_submission_collection.find_one({
            "competition_id": {"$in": comp_match},
            "user_email": _ci_email_eq(voter_email),
        })
        voter_has_reg = None if voter_has_sub else await competition_registration_collection.find_one({
            "competition_id": {"$in": comp_match},
            "$or": [{"user_email": _ci_email_eq(voter_email)}, {"email": _ci_email_eq(voter_email)}],
        })
        if voter_has_sub or voter_has_reg:
            can_user_vote = False
        else:
            v_q: Dict[str, Any] = {
                "competition_id": {"$in": comp_match},
                "voter_email": _ci_email_eq(voter_email),
            }
            v_q.update(CompetitionRoundService.build_round_filter(target_round))
            existing_votes = await audience_vote_collection.find(v_q).to_list(length=500)
            for ev in existing_votes:
                is_paid_ev = bool(ev.get("is_paid_pack"))
                if ev.get("submission_id"):
                    sid_low = str(ev["submission_id"]).strip().lower()
                    user_voted_targets.add(sid_low)
                    if is_paid_ev:
                        user_paid_voted_targets.add(sid_low)
                if ev.get("participant_id"):
                    pid_low = str(ev["participant_id"]).strip().lower()
                    user_voted_targets.add(pid_low)
                    if is_paid_ev:
                        user_paid_voted_targets.add(pid_low)

    qualified_cnt_for_round = len(qualified_emails) if target_round > 1 else len(visible_subs)

    if not visible_subs:
        empty_msg = (
            f"Round {target_round} is active — waiting for qualified contestants to upload their Round {target_round} entries."
            if (is_gallery_published and target_round > 1)
            else ("Submissions have not been published by admin yet." if not is_gallery_published else "No submissions available yet.")
        )
        return {
            "competition_id": comp_id_str,
            "competition_title": comp.get("title", "Competition"),
            "round_number": target_round,
            "current_round": curr_round,
            "total_rounds": len(rounds),
            "rounds": rounds,
            "qualified_contestant_count": qualified_cnt_for_round,
            "submissions_published": bool(is_gallery_published),
            "can_view_gallery": bool(is_gallery_published),
            "audience_voting_enabled": bool(comp.get("audience_voting_enabled", False)),
            "judge_scoring_enabled": bool(comp.get("judge_scoring_enabled", False)),
            "voting_status": voting_eval["effective_voting_status"],
            "voting_duration_days": voting_eval["voting_duration_days"],
            "voting_time": voting_eval["voting_duration_days"],
            "voting_starts_at": voting_eval["voting_starts_at"],
            "voting_ends_at": voting_eval["voting_ends_at"],
            "voting_remaining_seconds": voting_eval["voting_remaining_seconds"],
            "submissions_published_at": comp.get("submissions_published_at"),
            "can_vote": False,
            "can_user_vote": can_user_vote and bool(is_gallery_published),
            "can_unvote": can_user_vote and bool(is_gallery_published),
            "total_submissions": 0,
            "total_votes": 0,
            "submissions": [],
            "entries": [],
            "contestants": [],
            "message": empty_msg,
        }

    # Aggregate votes strictly for target_round
    vote_filter: Dict[str, Any] = {
        "$and": [
            {"competition_id": {"$in": comp_match}},
            CompetitionRoundService.build_round_filter(target_round),
        ]
    }

    all_votes = await audience_vote_collection.find(
        vote_filter,
        {"participant_id": 1, "submission_id": 1, "voting_power": 1},
    ).to_list(length=20000)
    sub_id_to_email = {str(s["_id"]): (s.get("user_email") or "").strip().lower() for s in visible_subs}
    vote_power_by_email: Dict[str, int] = {}
    vote_count_by_email: Dict[str, int] = {}
    for v in all_votes:
        raw_pid = str(v.get("participant_id") or "").strip()
        raw_sid = str(v.get("submission_id") or "").strip()
        target_em = (sub_id_to_email.get(raw_sid) or sub_id_to_email.get(raw_pid) or raw_pid).strip().lower()
        if target_em:
            vote_power_by_email[target_em] = vote_power_by_email.get(target_em, 0) + int(v.get("voting_power") or 1)
            vote_count_by_email[target_em] = vote_count_by_email.get(target_em, 0) + 1

    emails = list({(s.get("user_email") or "").strip().lower() for s in visible_subs if s.get("user_email")})
    users_map: Dict[str, dict] = {}
    if emails:
        usrs = await user_collection.find(
            _ci_email_in_query(emails),
            {
                "email": 1, "full_name": 1, "name": 1, "profile_photo": 1, "avatar": 1,
                "is_verified": 1, "is_id_verified": 1, "is_govt_id_verified": 1,
                "verified_badge": 1, "verified_tick": 1, "kyc_status": 1,
            },
        ).to_list(length=len(emails) * 2)
        users_map = {(u.get("email") or "").strip().lower(): u for u in usrs}

    entries: List[Dict[str, Any]] = []
    search_clean = search.strip().lower() if search and search.strip() else None

    for s in visible_subs:
        s_id = str(s["_id"])
        em = (s.get("user_email") or "").strip().lower()
        usr = users_map.get(em, {})
        p_name = str(
            usr.get("full_name")
            or usr.get("name")
            or s.get("user_name")
            or (em.split("@")[0].replace(".", " ").title() if "@" in em else "Contestant")
        )
        p_cat = str(s.get("category") or comp.get("category") or "General")
        media_meta = CompetitionStageService._extract_submission_media(s)
        urls = list(media_meta.get("all_urls") or [])
        primary_url = urls[0] if urls else ""

        if search_clean:
            haystack = f"{p_name} {s.get('title') or ''} {s.get('description') or ''} {p_cat}".lower()
            if search_clean not in haystack:
                continue

        is_v = bool(
            usr.get("is_verified")
            or usr.get("is_id_verified")
            or usr.get("is_govt_id_verified")
            or usr.get("verified_badge")
            or usr.get("verified_tick")
            or usr.get("kyc_status") == "VERIFIED"
        )
        has_voted = bool(s_id.lower() in user_voted_targets or (em and em in user_voted_targets))
        is_paid_vote = bool(
            s_id.lower() in user_paid_voted_targets or (em and em in user_paid_voted_targets)
        )
        v_power = vote_power_by_email.get(em, 0)
        v_cnt = vote_count_by_email.get(em, 0)

        entries.append({
            "_id": s_id,
            "submission_id": s_id,
            "participant_id": em or s_id,
            "competition_id": comp_id_str,
            "round_number": int(s.get("round_number") or 1),
            "user_name": p_name,
            "name": p_name,
            "profile_photo": str(usr.get("profile_photo") or usr.get("avatar") or ""),
            "is_verified": is_v,
            "verified_badge": is_v,
            "verified_tick": is_v,
            "category": p_cat,
            "title": s.get("title"),
            "description": s.get("description"),
            "files": s.get("files", {}),
            "media_type": media_meta["media_type"],
            "media_files": media_meta["media_files"],
            "image_urls": urls,
            "primary_image_url": primary_url,
            "artwork_url": primary_url,
            "image_url": primary_url,
            "video_url": s.get("video_url") or media_meta.get("video_url"),
            "youtube_url": media_meta.get("youtube_url"),
            "audio_url": s.get("audio_url") or media_meta.get("audio_url"),
            "submission_url": s.get("submission_url") or primary_url,
            "media_url": s.get("media_url") or primary_url,
            "audience_votes": v_power,
            "vote_count": v_cnt,
            "has_voted": has_voted,
            "is_paid_vote": is_paid_vote,
            "can_unvote": bool(can_user_vote and has_voted and not is_paid_vote),
            "submitted_at": s.get("submitted_at"),
            "published_at": s.get("published_at"),
        })

    if sort_by == "name":
        entries.sort(key=lambda x: (x.get("user_name") or "").lower())
    elif sort_by == "recent":
        entries.sort(key=lambda x: str(x.get("submitted_at") or ""), reverse=True)
    else:
        entries.sort(key=lambda x: x.get("audience_votes", 0), reverse=True)

    for idx, entry in enumerate(entries, start=1):
        entry["rank"] = idx

    paged = entries[skip : skip + limit]
    return {
        "competition_id": comp_id_str,
        "competition_title": comp.get("title", "Competition"),
        "round_number": target_round,
        "current_round": curr_round,
        "total_rounds": len(rounds),
        "rounds": rounds,
        "qualified_contestant_count": qualified_cnt_for_round,
        "submissions_published": True,
        "can_view_gallery": True,
        "audience_voting_enabled": bool(comp.get("audience_voting_enabled", False)),
        "judge_scoring_enabled": bool(comp.get("judge_scoring_enabled", False)),
        "voting_status": voting_eval["effective_voting_status"],
        "voting_duration_days": voting_eval["voting_duration_days"],
        "voting_time": voting_eval["voting_duration_days"],
        "voting_starts_at": voting_eval["voting_starts_at"],
        "voting_ends_at": voting_eval["voting_ends_at"],
        "voting_remaining_seconds": voting_eval["voting_remaining_seconds"],
        "submissions_published_at": comp.get("submissions_published_at"),
        "can_vote": can_vote_round,
        "can_user_vote": can_user_vote,
        "can_unvote": can_user_vote,
        "total_submissions": len(entries),
        "total_votes": sum(vote_power_by_email.values()),
        "skip": skip,
        "limit": limit,
        "submissions": paged,
        "entries": paged,
        "contestants": paged,
    }

@router.get("/competitions/{comp_id}/contestants/{submission_id}/feedbacks")
async def public_feedbacks(
    comp_id: str,
    submission_id: str,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    """Public API: Returns judge feedbacks for a contestant ONLY after results are published."""
    comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")
    if not is_public_leaderboard_enabled(comp):
        raise HTTPException(status_code=403, detail="Feedbacks available after results are published.")
    
    feedbacks = await judge_feedback_collection.find({
        "competition_id": comp_id, "submission_id": submission_id
    }).skip(skip).limit(limit).to_list(length=limit)
    for f in feedbacks:
        f["_id"] = str(f["_id"])
    return feedbacks

from app.api.deps import get_current_user
from app.core.database import (
    audience_vote_collection,
    competition_submission_collection,
    competition_registration_collection
)
from app.schemas.competition import VoteReq
from datetime import datetime, timezone

@router.get("/users/me/home/live-voting")
async def get_live_voting(user: dict = Depends(get_current_user)):
    """Returns competitions where audience voting is enabled and currently OPEN."""
    comps = await competition_collection.find({
        "audience_voting_enabled": True,
        "voting_status": "OPEN",
        "is_published": True
    }).to_list(length=50)
    
    res = []
    for c in comps:
        v_eval = evaluate_voting_window(c)
        if not v_eval["can_vote"]:
            continue
        res.append({
            "competition_id": str(c["_id"]),
            "title": c.get("title"),
            "image_url": c.get("image_url"),
            "voting_status": v_eval["effective_voting_status"],
            "voting_duration_days": v_eval["voting_duration_days"],
            "voting_starts_at": v_eval["voting_starts_at"],
            "voting_ends_at": v_eval["voting_ends_at"],
            "audience_voting_enabled": True
        })
    return res

def _comp_id_match_variants(comp: dict, comp_id: str) -> tuple[str, List[Any]]:
    comp_id_str = str(comp["_id"])
    comp_id_match: List[Any] = [comp_id_str, comp_id]
    if ObjectId.is_valid(comp_id_str):
        comp_id_match.append(ObjectId(comp_id_str))
    return comp_id_str, dedupe_id_variants(comp_id_match)


async def _find_vote_competition(comp_id: str) -> dict:
    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"_id": comp_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")
    return comp


async def _resolve_vote_target_docs(
    comp_id_match: List[Any],
    req_participant_id: str,
    target_round: Optional[int] = None,
):
    sub_conditions: List[Dict[str, Any]] = [
        {"user_email": _ci_email_eq(req_participant_id)} if "@" in req_participant_id else {"user_email": req_participant_id},
        {"_id": req_participant_id},
    ]
    if ObjectId.is_valid(req_participant_id):
        sub_conditions.append({"_id": ObjectId(req_participant_id)})

    submission = None
    if target_round is not None:
        submission = await competition_submission_collection.find_one({
            "$and": [
                {"competition_id": {"$in": comp_id_match}},
                {"$or": sub_conditions},
                {"status": {"$in": ["APPROVED", "SUBMITTED", "PENDING", "COMPLETED"]}},
                CompetitionRoundService.build_round_filter(int(target_round)),
            ]
        })
    if not submission:
        submission = await competition_submission_collection.find_one({
            "competition_id": {"$in": comp_id_match},
            "$or": sub_conditions,
            "status": {"$in": ["APPROVED", "SUBMITTED", "PENDING", "COMPLETED"]}
        })

    registration = None
    if not submission:
        reg_conditions: List[Dict[str, Any]] = [
            {"user_email": _ci_email_eq(req_participant_id)} if "@" in req_participant_id else {"user_email": req_participant_id},
            {"email": _ci_email_eq(req_participant_id)} if "@" in req_participant_id else {"email": req_participant_id},
            {"_id": req_participant_id},
        ]
        if ObjectId.is_valid(req_participant_id):
            reg_conditions.append({"_id": ObjectId(req_participant_id)})

        registration = await competition_registration_collection.find_one({
            "competition_id": {"$in": comp_id_match},
            "$or": reg_conditions
        })

    return submission, registration


def _build_round_vote_match(
    comp_id_match: List[Any],
    voter_email: str,
    req_participant_id: str,
    canonical_pid: str,
    sub_id_str: Optional[str],
    target_round: int,
) -> Dict[str, Any]:
    dup_filters: List[Dict[str, Any]] = [
        {"participant_id": _ci_email_eq(req_participant_id)} if "@" in req_participant_id else {"participant_id": req_participant_id},
        {"participant_id": _ci_email_eq(canonical_pid)} if "@" in canonical_pid else {"participant_id": canonical_pid},
    ]
    if sub_id_str:
        dup_filters.append({"participant_id": sub_id_str})
        dup_filters.append({"submission_id": sub_id_str})

    dup_query: Dict[str, Any] = {
        "competition_id": {"$in": comp_id_match},
        "$or": dup_filters,
        "voter_email": _ci_email_eq(voter_email),
    }
    if target_round == 1:
        dup_query["$and"] = [{"$or": [{"round_number": 1}, {"round_number": {"$exists": False}}, {"round_number": None}]}]
    else:
        dup_query["round_number"] = target_round
    return dup_query


async def _invalidate_vote_caches_and_broadcast(comp_id_str: str, comp_id: str, target_round: int) -> None:
    FastCache.delete(f"pub_lb_{comp_id_str}")
    FastCache.delete(f"pub_lb_{comp_id}")
    FastCache.delete(f"pub_gallery_{comp_id_str}")
    FastCache.delete(f"pub_gallery_{comp_id}")
    from app.core.websocket import ws_manager
    await ws_manager.broadcast_to_competition(
        comp_id_str,
        {"type": "LEADERBOARD_UPDATED", "round_number": target_round},
    )


async def _compute_contestant_vote_total(
    comp_id_match: List[Any],
    canonical_pid: str,
    sub_id_str: Optional[str],
    target_round: int,
) -> int:
    v_match: List[Dict[str, Any]] = [
        {"participant_id": _ci_email_eq(canonical_pid)} if "@" in canonical_pid else {"participant_id": canonical_pid}
    ]
    if sub_id_str:
        v_match.extend([{"participant_id": sub_id_str}, {"submission_id": sub_id_str}])
    agg_match: Dict[str, Any] = {
        "competition_id": {"$in": comp_id_match},
        "$or": v_match,
    }
    if target_round == 1:
        agg_match["$and"] = [{"$or": [{"round_number": 1}, {"round_number": {"$exists": False}}, {"round_number": None}]}]
    else:
        agg_match["round_number"] = target_round

    agg = await audience_vote_collection.aggregate([
        {"$match": agg_match},
        {"$group": {"_id": None, "total": {"$sum": {"$ifNull": ["$voting_power", 1]}}}}
    ]).to_list(1)
    return int(agg[0]["total"]) if agg else 0


async def _remove_non_paid_vote(
    comp_id_str: str,
    comp_id: str,
    comp_id_match: List[Any],
    dup_query: Dict[str, Any],
    canonical_pid: str,
    sub_id_str: Optional[str],
    target_round: int,
) -> Dict[str, Any]:
    non_paid_query = {**dup_query, "is_paid_pack": {"$ne": True}}
    non_paid_docs = await audience_vote_collection.find(non_paid_query).to_list(length=20)
    if not non_paid_docs:
        any_existing = await audience_vote_collection.find_one(dup_query)
        if any_existing and any_existing.get("is_paid_pack"):
            raise HTTPException(status_code=400, detail="Paid vote packs cannot be unvoted.")
        raise HTTPException(status_code=404, detail="You have not voted for this contestant in this round.")

    removed_votes = sum(int(d.get("voting_power") or 1) for d in non_paid_docs)
    ids_to_delete = [d["_id"] for d in non_paid_docs if d.get("_id") is not None]
    await audience_vote_collection.delete_many({"_id": {"$in": ids_to_delete}})

    await _invalidate_vote_caches_and_broadcast(comp_id_str, comp_id, target_round)
    updated_votes = await _compute_contestant_vote_total(comp_id_match, canonical_pid, sub_id_str, target_round)

    return {
        "message": "Vote removed successfully",
        "action": "unvoted",
        "voted": False,
        "has_voted": False,
        "round_number": target_round,
        "submission_id": sub_id_str,
        "participant_id": canonical_pid,
        "removed_votes": removed_votes,
        "audience_votes": updated_votes,
    }


@router.get("/competitions/{comp_id}/my-votes")
async def get_my_competition_votes(
    comp_id: str,
    round_number: Optional[int] = Query(None),
    user: dict = Depends(get_current_user),
):
    """Returns the authenticated user's votes for a competition/round along with backend can_vote/can_unvote flags."""
    comp = await _find_vote_competition(comp_id)
    comp_id_str, comp_id_match = _comp_id_match_variants(comp, comp_id)
    voter_email = (user.get("email") or "").strip().lower()
    if not voter_email:
        raise HTTPException(status_code=401, detail="Voter email not found in session.")

    voting_eval = evaluate_voting_window(comp)
    target_round = int(round_number or comp.get("current_round") or 1)

    v_q: Dict[str, Any] = {
        "competition_id": {"$in": comp_id_match},
        "voter_email": _ci_email_eq(voter_email),
    }
    if target_round == 1:
        v_q["$and"] = [{"$or": [{"round_number": 1}, {"round_number": {"$exists": False}}, {"round_number": None}]}]
    else:
        v_q["round_number"] = target_round

    docs = await audience_vote_collection.find(v_q).to_list(length=500)
    voted_pids: List[str] = []
    voted_sids: List[str] = []
    voted_ids_set: set[str] = set()
    votes_out: List[Dict[str, Any]] = []
    can_window_vote = bool(voting_eval["can_vote"])

    for d in docs:
        pid = str(d.get("participant_id") or "").strip()
        sid = str(d.get("submission_id") or "").strip()
        is_paid = bool(d.get("is_paid_pack"))
        if pid:
            voted_pids.append(pid)
            voted_ids_set.add(pid)
            voted_ids_set.add(pid.lower())
        if sid:
            voted_sids.append(sid)
            voted_ids_set.add(sid)
            voted_ids_set.add(sid.lower())
        votes_out.append({
            "participant_id": pid or None,
            "submission_id": sid or None,
            "is_paid_pack": is_paid,
            "voting_power": int(d.get("voting_power") or 1),
            "round_number": int(d.get("round_number") or target_round),
            "can_unvote": bool(can_window_vote and not is_paid),
        })

    return {
        "competition_id": comp_id_str,
        "round_number": target_round,
        "voting_status": voting_eval["effective_voting_status"],
        "can_vote": can_window_vote,
        "can_unvote": can_window_vote,
        "voted_participant_ids": sorted(set(voted_pids)),
        "voted_submission_ids": sorted(set(voted_sids)),
        "voted_ids": sorted(voted_ids_set),
        "votes": votes_out,
    }


@router.post("/competitions/{comp_id}/vote")
async def submit_audience_vote(comp_id: str, req: VoteReq, user: dict = Depends(get_current_user)):
    """Allows an authenticated user to submit a vote (or toggle/remove it when toggle=true) if voting is OPEN."""
    comp = await _find_vote_competition(comp_id)

    voting_eval = evaluate_voting_window(comp)
    if not voting_eval["can_vote"]:
        raise HTTPException(status_code=400, detail=voting_eval["reason"])

    comp_id_str, comp_id_match = _comp_id_match_variants(comp, comp_id)

    voter_email = (user.get("email") or "").strip().lower()
    if not voter_email:
        raise HTTPException(status_code=401, detail="Voter email not found in session.")
    voter_user_id = str(user.get("_id") or "").strip()

    req_participant_id = (req.participant_id or "").strip()
    if not req_participant_id:
        raise HTTPException(status_code=400, detail="Participant ID is required.")

    target_round = int(getattr(req, "round_number", None) or comp.get("current_round") or 1)
    submission, registration = await _resolve_vote_target_docs(comp_id_match, req_participant_id, target_round=target_round)

    if not submission and not registration:
        raise HTTPException(status_code=400, detail="Participant is not an eligible contestant.")

    if submission:
        sub_round = int(submission.get("round_number") or 1)
        if sub_round != target_round:
            raise HTTPException(
                status_code=400,
                detail=f"This entry belongs to Round {sub_round} and cannot receive votes in Round {target_round}."
            )

    is_gallery_published = bool(
        comp.get("submissions_published")
        or comp.get("gallery_published")
        or comp.get("public_voting_gallery_enabled")
    )
    if submission:
        if str(submission.get("status", "")).upper() == "REJECTED":
            raise HTTPException(status_code=400, detail="Rejected submissions cannot receive votes.")
        if submission.get("is_published_for_voting") is False and not is_gallery_published:
            raise HTTPException(status_code=400, detail="Submissions have not been published for public voting yet.")
        if ("submissions_published" in comp) and (not is_gallery_published) and (submission.get("is_published_for_voting") is not True):
            raise HTTPException(status_code=400, detail="Submissions have not been published for public voting yet.")
    elif comp.get("allow_image_upload") and not is_gallery_published:
        raise HTTPException(status_code=400, detail="Submissions have not been published for public voting yet.")

    # Target contestant info
    target_email = ""
    target_user_id = ""
    if submission:
        target_email = (submission.get("user_email") or "").strip().lower()
        target_user_id = str(submission.get("user_id") or "").strip()
    elif registration:
        target_email = (registration.get("user_email") or registration.get("email") or "").strip().lower()
        target_user_id = str(registration.get("user_id") or "").strip()

    # ── Rule 1: Self-Voting Prevention ──
    is_self_vote = False
    if target_email and target_email == voter_email:
        is_self_vote = True
    elif req_participant_id.lower() == voter_email:
        is_self_vote = True
    elif target_user_id and voter_user_id and target_user_id == voter_user_id:
        is_self_vote = True

    if is_self_vote:
        raise HTTPException(
            status_code=400,
            detail="Contestants cannot vote for their own submission."
        )

    # ── Rule 2: Competition Participant Prevention ──
    voter_has_sub = await competition_submission_collection.find_one({
        "competition_id": {"$in": comp_id_match},
        "user_email": _ci_email_eq(voter_email),
    })

    voter_has_reg = None
    if not voter_has_sub:
        voter_has_reg = await competition_registration_collection.find_one({
            "competition_id": {"$in": comp_id_match},
            "$or": [
                {"user_email": _ci_email_eq(voter_email)},
                {"email": _ci_email_eq(voter_email)},
            ]
        })

    if not voter_has_sub and not voter_has_reg:
        from app.core.database import registration_collection
        voter_has_legacy = await registration_collection.find_one({
            "activity_id": {"$in": comp_id_match},
            "email": _ci_email_eq(voter_email),
            "activity_type": "competition"
        })
        if voter_has_legacy:
            voter_has_reg = voter_has_legacy

    if voter_has_sub or voter_has_reg:
        raise HTTPException(
            status_code=400,
            detail="Participants of this competition are not eligible to vote. Audience voting is restricted to audience members and fans."
        )

    target_round = int(getattr(req, "round_number", None) or comp.get("current_round") or 1)

    if target_round > 1 and target_email:
        target_reg = registration or await competition_registration_collection.find_one({
            "competition_id": {"$in": comp_id_match},
            "$or": [
                {"user_email": _ci_email_eq(target_email)},
                {"email": _ci_email_eq(target_email)},
            ],
        })
        if not CompetitionRoundService.is_registration_qualified_for_round(target_reg, target_round):
            raise HTTPException(
                status_code=400,
                detail=f"This contestant is not qualified for Round {target_round}."
            )

    # ── Rule 3: Prevent duplicate voting (or toggle off non-paid vote when toggle=True) ──
    canonical_pid = target_email or req_participant_id
    sub_id_str = str(submission["_id"]) if submission else None

    dup_query = _build_round_vote_match(
        comp_id_match, voter_email, req_participant_id, canonical_pid, sub_id_str, target_round
    )
    existing_vote = await audience_vote_collection.find_one(dup_query)
    if existing_vote:
        if getattr(req, "toggle", False) and not getattr(req, "is_paid_pack", False):
            return await _remove_non_paid_vote(
                comp_id_str, comp_id, comp_id_match, dup_query, canonical_pid, sub_id_str, target_round
            )
        raise HTTPException(status_code=400, detail="You have already voted for this contestant in this round.")

    from app.core.database import website_settings_collection
    v_settings = await website_settings_collection.find_one({"_id": "voting_settings"}) or {}

    if getattr(req, "is_paid_pack", False):
        if not req.payment_reference:
            raise HTTPException(status_code=400, detail="Payment reference is required for paid vote packs.")
        voting_power = v_settings.get("voting_power_paid", 10)
    elif getattr(req, "source", "WEBSITE") == "MOBILE_APP":
        voting_power = v_settings.get("voting_power_mobile", 5)
    else:
        voting_power = v_settings.get("voting_power_website", 1)

    vote_doc = {
        "competition_id": comp_id_str,
        "participant_id": canonical_pid,
        "submission_id": sub_id_str,
        "voter_email": voter_email,
        "source": getattr(req, "source", "WEBSITE"),
        "is_paid_pack": getattr(req, "is_paid_pack", False),
        "voting_power": voting_power,
        "round_number": target_round,
        "created_at": datetime.now(timezone.utc)
    }
    await audience_vote_collection.insert_one(vote_doc)

    await _invalidate_vote_caches_and_broadcast(comp_id_str, comp_id, target_round)
    updated_votes = await _compute_contestant_vote_total(comp_id_match, canonical_pid, sub_id_str, target_round)

    return {
        "message": "Vote submitted successfully",
        "action": "voted",
        "voted": True,
        "has_voted": True,
        "round_number": target_round,
        "submission_id": sub_id_str,
        "participant_id": canonical_pid,
        "voting_power": voting_power,
        "audience_votes": updated_votes or voting_power,
    }


@router.delete("/competitions/{comp_id}/vote")
async def remove_audience_vote(
    comp_id: str,
    participant_id: str = Query(..., description="Contestant email, participant_id, or submission_id to unvote"),
    round_number: Optional[int] = Query(None, description="Round number (defaults to active competition round)"),
    user: dict = Depends(get_current_user),
):
    """Allows an authenticated user to remove (unvote) their existing non-paid vote while voting is OPEN."""
    comp = await _find_vote_competition(comp_id)
    voting_eval = evaluate_voting_window(comp)
    if not voting_eval["can_vote"]:
        raise HTTPException(status_code=400, detail=voting_eval["reason"])

    comp_id_str, comp_id_match = _comp_id_match_variants(comp, comp_id)
    voter_email = (user.get("email") or "").strip().lower()
    if not voter_email:
        raise HTTPException(status_code=401, detail="Voter email not found in session.")

    req_participant_id = (participant_id or "").strip()
    if not req_participant_id:
        raise HTTPException(status_code=400, detail="Participant ID is required.")

    target_round = int(round_number or comp.get("current_round") or 1)
    submission, registration = await _resolve_vote_target_docs(comp_id_match, req_participant_id, target_round=target_round)
    target_email = ""
    if submission:
        target_email = (submission.get("user_email") or "").strip().lower()
    elif registration:
        target_email = (registration.get("user_email") or registration.get("email") or "").strip().lower()

    canonical_pid = target_email or req_participant_id
    sub_id_str = str(submission["_id"]) if submission else None

    dup_query = _build_round_vote_match(
        comp_id_match, voter_email, req_participant_id, canonical_pid, sub_id_str, target_round
    )
    return await _remove_non_paid_vote(
        comp_id_str, comp_id, comp_id_match, dup_query, canonical_pid, sub_id_str, target_round
    )

def _paginate_leaderboard_payload(
    payload: Dict[str, Any],
    skip: int = 0,
    limit: Optional[int] = None,
    include_categories: bool = True,
) -> Dict[str, Any]:
    """Slice a cached leaderboard payload without recomputing rankings or mutating the cache."""
    res = dict(payload)
    full_lb = list(payload.get("leaderboard") or [])
    total = len(full_lb)
    if limit is not None:
        sliced = full_lb[skip : skip + limit]
    elif skip > 0:
        sliced = full_lb[skip:]
    else:
        sliced = full_lb

    res["leaderboard"] = sliced
    res["total"] = total
    res["skip"] = skip
    res["limit"] = limit
    res["has_more"] = (skip + len(sliced)) < total
    if not include_categories:
        res["category_leaderboards"] = {}
    return res


@router.get("/competitions/{comp_id}/rounds")
async def get_public_competition_rounds(comp_id: str):
    """
    Public API: Returns all configured rounds and their statuses for a competition.
    Shows the round progression (e.g. Round 1 / Prelims -> Round 2 / Semi-Finals -> Round 3 / Finals).
    """
    return await FastCache.cached_or_fetch(
        f"pub_rounds_{comp_id}",
        15,
        lambda: CompetitionRoundService.get_rounds(comp_id),
    )

@router.get("/competitions/{comp_id}/rounds/{round_number}/leaderboard")
async def get_public_round_leaderboard(
    comp_id: str,
    round_number: int,
    category: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: Optional[int] = Query(None, ge=1, le=500),
    include_categories: bool = Query(True),
):
    """
    Public API: Returns the independent official or provisional leaderboard for a specific round (1st, 2nd, 3rd place),
    with high-speed in-memory caching and optional pagination.
    """
    payload = await FastCache.cached_or_fetch(
        f"pub_lb_{comp_id}_{category or ''}_r{round_number}",
        6,
        lambda: CompetitionRoundService.get_round_leaderboard(
            comp_id, round_number=round_number, category=category, public_view=True
        ),
    )
    return _paginate_leaderboard_payload(payload, skip=skip, limit=limit, include_categories=include_categories)

@router.get("/competitions/{comp_id}/rounds/{round_number}/contestants")
async def get_public_round_contestants(
    comp_id: str,
    round_number: int,
    category: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: Optional[int] = Query(None, ge=1, le=500),
):
    """
    Public API: Returns the list of qualified contestants for a specific round with optional pagination.
    """
    res = await FastCache.cached_or_fetch(
        f"pub_rc_{comp_id}_{category or ''}_r{round_number}",
        10,
        lambda: CompetitionRoundService.get_round_contestants(comp_id, round_number=round_number, category=category),
    )
    if limit is None and skip == 0:
        return res
    out = dict(res)
    contestants = list(res.get("contestants") or [])
    total = len(contestants)
    sliced = contestants[skip : skip + limit] if limit is not None else contestants[skip:]
    out["contestants"] = sliced
    out["total"] = total
    out["skip"] = skip
    out["limit"] = limit
    out["has_more"] = (skip + len(sliced)) < total
    return out

async def _calc_provisional_leaderboard(
    comp_id: str,
    category: Optional[str] = None,
    round_number: Optional[int] = None
):
    if round_number is not None:
        return await CompetitionRoundService.get_round_leaderboard(
            comp_id, round_number=round_number, category=category, public_view=True
        )

    from app.services.ranking_service import RankingService
    from app.core.database import (
        judge_score_collection,
        competition_registration_collection,
        user_collection,
        leaderboard_result_collection,
        db
    )

    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"_id": comp_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    # If rounds are configured and current_round > 1, default to round-specific calculation
    if comp.get("rounds") and len(comp.get("rounds", [])) > 1:
        curr_r = int(comp.get("current_round") or 1)
        return await CompetitionRoundService.get_round_leaderboard(
            comp_id, round_number=curr_r, category=category, public_view=True
        )

    if not is_public_leaderboard_enabled(comp):
        raw_cats = comp.get("categories", [])
        all_cats: List[str] = []
        if isinstance(raw_cats, list):
            for c in raw_cats:
                name = c.get("name") if isinstance(c, dict) else str(c)
                if name and str(name).strip() and str(name).strip() not in all_cats:
                    all_cats.append(str(name).strip())
        return {
            "ranking_mode": comp.get("ranking_mode") or "JUDGES_SCORE_ONLY",
            "is_published": False,
            "score_visible_for_public": False,
            "category": category,
            "categories": all_cats,
            "leaderboard": [],
            "category_leaderboards": {},
        }

    # If officially published snapshot exists, return the latest one
    if comp.get("result_status") == "PUBLISHED" or comp.get("results_published"):
        comp_id_variants = [str(comp_id), str(comp["_id"])]
        if ObjectId.is_valid(str(comp["_id"])):
            comp_id_variants.append(ObjectId(str(comp["_id"])))
        snapshot = await db["result_snapshots"].find_one(
            {"competition_id": {"$in": comp_id_variants}, "is_published": True},
            sort=[("calculated_at", -1)],
        )
        if snapshot and snapshot.get("leaderboard"):
            cat_lbs = snapshot.get("category_leaderboards") or {}
            all_cats = snapshot.get("categories") or list(cat_lbs.keys()) or [c.get("name") for c in comp.get("categories", []) if isinstance(c, dict) and c.get("name")]
            target_lb = snapshot["leaderboard"]
            if category and category.strip():
                c_clean = category.strip()
                if c_clean in cat_lbs:
                    target_lb = cat_lbs[c_clean]
                else:
                    target_lb = [x for x in target_lb if (x.get("category") or "").strip().lower() == c_clean.lower()]
            return {
                "ranking_mode": snapshot.get("ranking_mode", "FINAL"),
                "is_published": True,
                "score_visible_for_public": True,
                "category": category,
                "categories": all_cats,
                "leaderboard": target_lb,
                "category_leaderboards": cat_lbs
            }

    # Gather all participant candidates from submissions, registrations, and existing leaderboard docs
    submissions = await competition_submission_collection.find({
        "competition_id": comp_id,
        "status": {"$in": ["APPROVED", "SUBMITTED", "PENDING", "COMPLETED"]}
    }).to_list(length=5000)

    registrations = await competition_registration_collection.find({
        "competition_id": comp_id
    }).to_list(length=5000)

    # Build unique mapping of participants
    participants_map = {}
    for sub in submissions:
        email = sub.get("user_email")
        if email:
            urls, primary_url = _extract_pub_submission_media(sub)
            participants_map[email] = {
                "user_email": email,
                "submission_id": str(sub["_id"]),
                "sub_name": sub.get("user_name") or sub.get("name"),
                "category": sub.get("category"),
                "files": sub.get("files", {}),
                "image_urls": urls,
                "primary_image_url": primary_url,
                "artwork_url": primary_url,
                "title": sub.get("title"),
            }

    for reg in registrations:
        email = reg.get("user_email") or reg.get("email")
        if email:
            if email in participants_map:
                if reg.get("category"):
                    participants_map[email]["category"] = reg.get("category")
            else:
                participants_map[email] = {
                    "user_email": email,
                    "submission_id": str(reg.get("submission_id") or ""),
                    "sub_name": reg.get("name") or reg.get("participant_name"),
                    "category": reg.get("category"),
                }

    # Also check if leaderboard_result_collection already has ranked entries
    lb_docs = await leaderboard_result_collection.find({"competition_id": comp_id}).to_list(length=1000)
    for lb in lb_docs:
        email = lb.get("email") or lb.get("participant_id") or lb.get("user_email")
        if email:
            if email in participants_map:
                if lb.get("category") and not participants_map[email].get("category"):
                    participants_map[email]["category"] = lb.get("category")
            else:
                participants_map[email] = {
                    "user_email": email,
                    "submission_id": str(lb.get("submission_id") or ""),
                    "sub_name": lb.get("name"),
                    "category": lb.get("category"),
                }

    max_judge_score = sum(crit.get("max_score", 0) for crit in comp.get("judging_criteria", []))
    participants_data = []
    max_audience_votes = 0

    emails = list(participants_map.keys())
    all_votes_docs, all_score_docs, user_docs = await asyncio.gather(
        audience_vote_collection.find(
            {"competition_id": {"$in": [comp_id, str(comp_id)]}},
            {"participant_id": 1, "submission_id": 1, "voting_power": 1},
        ).to_list(length=50000),
        judge_score_collection.find(
            {"competition_id": comp_id},
            {"participant_id": 1, "user_email": 1, "submission_id": 1, "total_score": 1, "scores": 1},
        ).to_list(length=20000),
        user_collection.find(
            _ci_email_in_query(emails),
            {
                "email": 1,
                "full_name": 1,
                "name": 1,
                "profile_photo": 1,
                "is_verified": 1,
                "is_id_verified": 1,
                "is_govt_id_verified": 1,
                "verified_badge": 1,
                "verified_tick": 1,
                "kyc_status": 1,
            },
        ).to_list(length=max(len(emails) * 2, 10))
        if emails
        else asyncio.sleep(0, result=[]),
    )

    users_by_email: Dict[str, Dict[str, Any]] = {
        (u.get("email") or "").strip().lower(): u for u in user_docs if u.get("email")
    }

    # Pre-index submission_id -> owner emails so each vote/score doc maps cleanly without N+1 queries
    sub_to_emails: Dict[str, List[str]] = {}
    for email, p_info in participants_map.items():
        sid = p_info.get("submission_id") or ""
        if sid:
            sub_to_emails.setdefault(sid, []).append(email)

    votes_by_email: Dict[str, int] = {}
    for v in all_votes_docs:
        power = int(v.get("voting_power", 1) or 0)
        pid = v.get("participant_id")
        v_sid = str(v.get("submission_id") or "")
        matched_emails = set()
        if pid in participants_map:
            matched_emails.add(pid)
        if pid and pid in sub_to_emails:
            matched_emails.update(sub_to_emails[pid])
        if v_sid and v_sid in sub_to_emails:
            matched_emails.update(sub_to_emails[v_sid])
        for target_email in matched_emails:
            votes_by_email[target_email] = votes_by_email.get(target_email, 0) + power

    scores_by_email: Dict[str, List[float]] = {}
    for s in all_score_docs:
        val: Optional[float] = None
        if s.get("total_score") is not None and s.get("total_score") > 0:
            val = float(s["total_score"])
        elif s.get("scores") and isinstance(s["scores"], dict):
            val = float(sum(s["scores"].values()))
        if val is None:
            continue
        matched_emails = set()
        for k in (s.get("participant_id"), s.get("user_email")):
            if k in participants_map:
                matched_emails.add(k)
        s_sid = str(s.get("submission_id") or "")
        if s_sid and s_sid in sub_to_emails:
            matched_emails.update(sub_to_emails[s_sid])
        for target_email in matched_emails:
            scores_by_email.setdefault(target_email, []).append(val)

    lb_score_by_key: Dict[str, float] = {}
    for lb in lb_docs:
        score_val = float(lb.get("total_score") or lb.get("score") or 0.0)
        for k in (lb.get("participant_id"), lb.get("email"), lb.get("submission_id")):
            if k:
                k_str = str(k)
                if k_str not in lb_score_by_key:
                    lb_score_by_key[k_str] = score_val

    for email, p_info in participants_map.items():
        sub_id = p_info.get("submission_id") or ""
        votes = votes_by_email.get(email, 0)
        if votes > max_audience_votes:
            max_audience_votes = votes

        score_sums = scores_by_email.get(email, [])
        total_judge = (sum(score_sums) / len(score_sums)) if score_sums else 0.0
        if total_judge == 0.0:
            total_judge = (
                lb_score_by_key.get(email)
                or (lb_score_by_key.get(sub_id) if sub_id else None)
                or 0.0
            )

        user_doc = users_by_email.get(email) or {}
        display_name = (
            user_doc.get("full_name")
            or user_doc.get("name")
            or p_info.get("sub_name")
            or email.split("@")[0].replace(".", " ").title()
        )
        avatar = user_doc.get("profile_photo") or ""
        is_user_verified = bool(
            user_doc.get("is_verified")
            or user_doc.get("is_id_verified")
            or user_doc.get("is_govt_id_verified")
            or user_doc.get("verified_badge")
            or user_doc.get("verified_tick")
            or user_doc.get("kyc_status") == "VERIFIED"
        )

        p_category = p_info.get("category") or comp.get("category") or "General"
        participants_data.append({
            "participant_id": email,
            "email": email,
            "name": display_name,
            "profile_photo": avatar,
            "category": p_category,
            "submission_id": sub_id or None,
            "artwork_url": p_info.get("artwork_url", ""),
            "primary_image_url": p_info.get("primary_image_url", ""),
            "image_urls": p_info.get("image_urls", []),
            "files": p_info.get("files", {}),
            "title": p_info.get("title"),
            "audience_votes": votes,
            "judge_score": total_judge,
            "is_verified": is_user_verified,
            "verified_badge": is_user_verified,
            "verified_tick": is_user_verified
        })

    has_active_voting = bool(
        comp.get("audience_voting_enabled")
        and str(comp.get("voting_status") or "").upper() == "OPEN"
    )
    if not has_active_voting:
        participants_data = [
            p
            for p in participants_data
            if float(p.get("judge_score") or 0.0) > 0.0 or int(p.get("audience_votes") or 0) > 0
        ]

    final_leaderboard = RankingService.calculate_leaderboard(participants_data, max_audience_votes, max_judge_score, comp)
    category_leaderboards = RankingService.calculate_category_leaderboards(final_leaderboard)
    all_cats = [c.get("name") for c in comp.get("categories", []) if isinstance(c, dict) and c.get("name")]
    for k in category_leaderboards.keys():
        if k not in all_cats:
            all_cats.append(k)

    target_lb = final_leaderboard
    if category and category.strip():
        c_clean = category.strip()
        target_lb = category_leaderboards.get(c_clean, [
            x for x in final_leaderboard if (x.get("category") or "").strip().lower() == c_clean.lower()
        ])

    is_score_pub = is_public_leaderboard_enabled(comp)
    return {
        "ranking_mode": final_leaderboard[0]["ranking_mode"] if final_leaderboard else "UNKNOWN",
        "is_published": is_score_pub,
        "score_visible_for_public": is_score_pub,
        "category": category,
        "categories": all_cats,
        "leaderboard": target_lb if is_score_pub else [],
        "category_leaderboards": category_leaderboards if is_score_pub else {}
    }


@router.get("/competitions/{comp_id}/leaderboard")
async def provisional_leaderboard(
    comp_id: str,
    category: Optional[str] = Query(None),
    round_number: Optional[int] = Query(None),
    skip: int = Query(0, ge=0),
    limit: Optional[int] = Query(None, ge=1, le=500),
    include_categories: bool = Query(True),
):
    """Returns the real-time provisional leaderboard calculated by the ranking service, supporting round, category, and pagination with high-speed in-memory caching."""
    payload = await FastCache.cached_or_fetch(
        f"pub_lb_{comp_id}_{category or ''}_{round_number or ''}",
        6,
        lambda: _calc_provisional_leaderboard(comp_id, category, round_number),
    )
    return _paginate_leaderboard_payload(payload, skip=skip, limit=limit, include_categories=include_categories)
