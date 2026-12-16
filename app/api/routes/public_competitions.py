import asyncio
from fastapi import APIRouter, HTTPException, Depends, Query
from typing import Optional, List, Dict, Any
from bson import ObjectId
from app.core.cache import FastCache
from app.core.database import judge_feedback_collection, competition_collection, leaderboard_result_collection
from app.services.competition_stage_service import CompetitionStageService
from app.services.competition_lifecycle import dedupe_id_variants
from app.services.competition_round_service import (
    CompetitionRoundService,
    is_public_leaderboard_enabled,
)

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
            usrs = await user_collection.find({"email": {"$in": emails}}).to_list(length=len(emails) * 2)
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
    snapshot = await result_snapshots_collection.find_one({
        "$or": [{"competition_id": comp_id}, {"competition_id": str(comp["_id"])}],
        "is_published": True
    })
    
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
    return snapshot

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
        res.append({
            "competition_id": str(c["_id"]),
            "title": c.get("title"),
            "image_url": c.get("image_url"),
            "voting_status": c.get("voting_status"),
            "audience_voting_enabled": True
        })
    return res

@router.post("/competitions/{comp_id}/vote")
async def submit_audience_vote(comp_id: str, req: VoteReq, user: dict = Depends(get_current_user)):
    """Allows an authenticated user to submit a vote if voting is OPEN."""
    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"_id": comp_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")
    
    if not comp.get("audience_voting_enabled"):
        raise HTTPException(status_code=400, detail="Audience voting is not enabled for this competition.")
        
    if not comp.get("audience_voting_enabled") and comp.get("voting_status", "OPEN") != "OPEN":
        raise HTTPException(status_code=400, detail="Voting is currently closed.")

    comp_id_str = str(comp["_id"])
    comp_id_match = [comp_id_str, comp_id]
    if ObjectId.is_valid(comp_id_str):
        comp_id_match.append(ObjectId(comp_id_str))

    voter_email = (user.get("email") or "").strip().lower()
    if not voter_email:
        raise HTTPException(status_code=401, detail="Voter email not found in session.")
    voter_user_id = str(user.get("_id") or "").strip()

    req_participant_id = (req.participant_id or "").strip()
    if not req_participant_id:
        raise HTTPException(status_code=400, detail="Participant ID is required.")

    # Look up target contestant / submission
    sub_conditions = [
        {"user_email": req_participant_id},
        {"_id": req_participant_id}
    ]
    if ObjectId.is_valid(req_participant_id):
        sub_conditions.append({"_id": ObjectId(req_participant_id)})

    submission = await competition_submission_collection.find_one({
        "competition_id": {"$in": comp_id_match}, 
        "$or": sub_conditions,
        "status": {"$in": ["APPROVED", "SUBMITTED", "PENDING", "COMPLETED"]}
    })

    registration = None
    if not submission:
        reg_conditions = [
            {"user_email": req_participant_id},
            {"email": req_participant_id},
            {"_id": req_participant_id}
        ]
        if ObjectId.is_valid(req_participant_id):
            reg_conditions.append({"_id": ObjectId(req_participant_id)})

        registration = await competition_registration_collection.find_one({
            "competition_id": {"$in": comp_id_match},
            "$or": reg_conditions
        })

    if not submission and not registration:
        raise HTTPException(status_code=400, detail="Participant is not an eligible contestant.")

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
    # Contestants are strictly forbidden from voting for their own submission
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
    # A registered participant in this competition cannot cast audience votes
    voter_has_sub = await competition_submission_collection.find_one({
        "competition_id": {"$in": comp_id_match},
        "user_email": voter_email
    })

    voter_has_reg = None
    if not voter_has_sub:
        voter_has_reg = await competition_registration_collection.find_one({
            "competition_id": {"$in": comp_id_match},
            "$or": [
                {"user_email": voter_email},
                {"email": voter_email}
            ]
        })

    if not voter_has_sub and not voter_has_reg:
        from app.core.database import registration_collection
        voter_has_legacy = await registration_collection.find_one({
            "activity_id": {"$in": comp_id_match},
            "email": voter_email,
            "activity_type": "competition"
        })
        if voter_has_legacy:
            voter_has_reg = voter_has_legacy

    if voter_has_sub or voter_has_reg:
        raise HTTPException(
            status_code=400,
            detail="Participants of this competition are not eligible to vote. Audience voting is restricted to audience members and fans."
        )

    target_round = getattr(req, "round_number", None) or comp.get("current_round") or 1

    # ── Rule 3: Prevent duplicate voting (1 vote per user per contestant per round) ──
    canonical_pid = target_email or req_participant_id
    sub_id_str = str(submission["_id"]) if submission else None

    dup_filters = [
        {"participant_id": req_participant_id},
        {"participant_id": canonical_pid}
    ]
    if sub_id_str:
        dup_filters.append({"participant_id": sub_id_str})
        dup_filters.append({"submission_id": sub_id_str})

    dup_query = {
        "competition_id": {"$in": comp_id_match},
        "$or": dup_filters,
        "voter_email": user["email"]
    }
    if target_round == 1:
        dup_query["$and"] = [{"$or": [{"round_number": 1}, {"round_number": {"$exists": False}}, {"round_number": None}]}]
    else:
        dup_query["round_number"] = target_round

    existing_vote = await audience_vote_collection.find_one(dup_query)
    if existing_vote:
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
        "voter_email": user["email"],
        "source": getattr(req, "source", "WEBSITE"),
        "is_paid_pack": getattr(req, "is_paid_pack", False),
        "voting_power": voting_power,
        "round_number": target_round,
        "created_at": datetime.now(timezone.utc)
    }
    await audience_vote_collection.insert_one(vote_doc)
    
    from app.core.websocket import ws_manager
    await ws_manager.broadcast_to_competition(comp_id_str, {"type": "LEADERBOARD_UPDATED", "round_number": target_round})
    
    return {"message": "Vote submitted successfully", "round_number": target_round}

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

    # If officially published snapshot exists, return it
    if comp.get("result_status") == "PUBLISHED" or comp.get("results_published"):
        snapshot = await db["result_snapshots"].find_one({"competition_id": comp_id, "is_published": True})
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
            participants_map[email] = {
                "user_email": email,
                "submission_id": str(sub["_id"]),
                "sub_name": sub.get("name"),
                "category": sub.get("category"),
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
            {"email": {"$in": emails}},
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
        u.get("email"): u for u in user_docs if u.get("email")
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
