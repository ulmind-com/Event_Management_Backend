import re
from fastapi import APIRouter, Depends, HTTPException, Query
from typing import Optional, List, Dict, Any
from bson import ObjectId
from app.api.deps import get_current_user
from app.core.database import (
    competition_collection,
    competition_submission_collection,
    competition_registration_collection,
    registration_collection,
    judge_score_collection,
    judge_assignment_collection,
    judging_session_collection,
    draft_score_collection,
    judge_feedback_collection,
    coi_skip_collection,
    leaderboard_result_collection,
    user_collection
)
from app.schemas.competition import (
    ScoreReq, SubmissionStatus, DraftScoreReq, COISkipReq,
    JudgeFeedbackReq, SessionPINReq
)
from app.core.websocket import ws_manager
from app.services.competition_stage_service import CompetitionStageService
from app.services.competition_round_service import CompetitionRoundService
from app.services.competition_lifecycle import dedupe_id_variants
from datetime import datetime, timezone

router = APIRouter()

# ══════════════════════════════════════════════
# AUTH HELPERS
# ══════════════════════════════════════════════

async def get_current_judge(user: dict = Depends(get_current_user)):
    """Verifies that the current user has the JUDGE role."""
    if str(user.get("role") or "").upper().strip() != "JUDGE":
        raise HTTPException(status_code=403, detail="Not authorized as judge")
    stat = str(user.get("status") or "").upper().strip()
    if stat and stat not in ["ACTIVE", "VERIFIED", "APPROVED"]:
        raise HTTPException(status_code=403, detail="Judge account is not active")
    return user

async def verify_judge_assignment(judge_email: str, competition_id: str):
    """Verifies that the judge is strictly assigned to this competition."""
    clean_email = (judge_email or "").strip()
    clean_cid = str(competition_id).strip()
    comp_matches = [clean_cid]
    if ObjectId.is_valid(clean_cid):
        comp_matches.append(ObjectId(clean_cid))

    assignment = await judge_assignment_collection.find_one({
        "judge_email": {"$regex": f"^{re.escape(clean_email)}$", "$options": "i"},
        "competition_id": {"$in": comp_matches}
    })
    if not assignment:
        raise HTTPException(status_code=403, detail="You are not authorized to view or score this competition.")

async def verify_session_pin(judge_email: str, comp_id: str):
    """If a live session with PIN exists, verify judge has validated it."""
    clean_cid = str(comp_id).strip()
    comp_matches = [clean_cid]
    if ObjectId.is_valid(clean_cid):
        comp_matches.append(ObjectId(clean_cid))

    session = await judging_session_collection.find_one({
        "competition_id": {"$in": comp_matches}, "status": "OPEN"
    })
    if not session:
        raise HTTPException(status_code=403, detail="Live judging session is not open for this competition.")
    if session.get("pin"):
        clean_email = (judge_email or "").strip().lower()
        verified_judges = [(j or "").strip().lower() for j in session.get("verified_judges", [])]
        if clean_email not in verified_judges:
            raise HTTPException(status_code=403, detail="You must verify the session PIN before scoring.")

# ══════════════════════════════════════════════
# 1. BASIC JUDGE APIs
# ══════════════════════════════════════════════

@router.get("/")
async def list_assigned_competitions(judge: dict = Depends(get_current_judge)):
    """Returns only competitions the judge is assigned to."""
    clean_email = (judge.get("email") or "").strip()
    assignments = await judge_assignment_collection.find({
        "judge_email": {"$regex": f"^{re.escape(clean_email)}$", "$options": "i"}
    }).to_list(length=100)
    
    if not assignments:
        return []

    valid_ids = []
    str_ids = []
    for a in assignments:
        cid = str(a.get("competition_id", "")).strip()
        if cid:
            str_ids.append(cid)
            if ObjectId.is_valid(cid):
                valid_ids.append(ObjectId(cid))
                
    if not str_ids:
        return []

    comps = await competition_collection.find({
        "$or": [
            {"_id": {"$in": valid_ids}},
            {"_id": {"$in": str_ids}},
            {"id": {"$in": str_ids}}
        ]
    }).to_list(length=100)

    # Pre-fetch session open statuses
    all_target_cids = str_ids + valid_ids
    open_sessions = await judging_session_collection.find({
        "competition_id": {"$in": all_target_cids},
        "status": "OPEN"
    }).to_list(length=100)
    open_comp_ids = {str(s["competition_id"]) for s in open_sessions}
    pin_required_ids = {str(s["competition_id"]) for s in open_sessions if s.get("pin")}

    for c in comps:
        cid_str = str(c["_id"])
        c["_id"] = cid_str
        c["session_open"] = cid_str in open_comp_ids
        c["pin_required"] = cid_str in pin_required_ids
        for k, v in list(c.items()):
            if isinstance(v, ObjectId):
                c[k] = str(v)

    return comps

def extract_submission_url(sub: dict) -> str:
    """Extracts a valid previewable or downloadable URL from submission data."""
    # 1. Direct fields
    for k in ["submission_url", "media_url", "file_url", "url", "link"]:
        val = sub.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()

    # 2. In files dict, list, or str
    files = sub.get("files")
    if isinstance(files, str) and files.strip():
        return files.strip()
    elif isinstance(files, dict):
        for key in ["submission_file", "file", "url", "submission_url", "video", "audio", "document"]:
            val = files.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for val in files.values():
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif isinstance(files, (list, tuple)) and files:
        first = files[0]
        if isinstance(first, str) and first.strip():
            return first.strip()
        elif isinstance(first, dict):
            for val in first.values():
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


@router.get("/{comp_id}/contestants")
async def list_contestants(
    comp_id: str,
    category: Optional[str] = Query(None),
    only_present: bool = Query(False, description="Filter strictly to confirmed present participants from final list"),
    round_number: Optional[int] = Query(None, description="Round number, defaults to active competition round"),
    judge: dict = Depends(get_current_judge)
):
    """
    Returns approved submissions for this competition with scoring status and enriched contestant profiles:
    - User Table Join: full_name, profile_photo / avatar
    - Registration Table Join: registration_reference (CRG-xxxxx), participant name, phone
    - Formatted submission_url & media_url for instant preview
    - Round-Aware: returns contestants and scoring status for the specified round (defaults to active round)
    """
    await verify_judge_assignment(judge["email"], comp_id)

    # Fetch competition live_stage context
    c_query = [{"competition_id": str(comp_id)}]
    if ObjectId.is_valid(comp_id):
        c_query.append({"competition_id": ObjectId(comp_id)})

    comp_doc = await competition_collection.find_one({
        "$or": [{"_id": ObjectId(comp_id)} if ObjectId.is_valid(comp_id) else {"_id": comp_id}, {"id": comp_id}]
    })
    live_stage = (comp_doc.get("live_stage") or {}) if comp_doc else {}
    curr_stage_performer = live_stage.get("current_performer") or {}
    curr_sub_id = str(curr_stage_performer.get("submission_id", "")).strip()
    curr_stage_email = (curr_stage_performer.get("user_email") or "").strip().lower()
    target_round = int(round_number) if round_number is not None else int((comp_doc.get("current_round") if comp_doc else 1) or 1)

    sub_query = {
        "$or": [{"competition_id": str(comp_id)}],
        "status": {"$in": [SubmissionStatus.SUBMITTED.value, SubmissionStatus.APPROVED.value, "Scored"]}
    }
    if ObjectId.is_valid(comp_id):
        sub_query["$or"].append({"competition_id": ObjectId(comp_id)})

    subs = await competition_submission_collection.find(sub_query).to_list(length=5000)

    # Fetch all scores submitted by this judge for this competition and round
    score_filter: Dict[str, Any] = {
        "competition_id": str(comp_id),
        "judge_email": judge["email"]
    }
    if target_round == 1:
        score_filter["$or"] = [{"round_number": 1}, {"round_number": {"$exists": False}}, {"round_number": None}]
    else:
        score_filter["round_number"] = target_round

    existing_scores = await judge_score_collection.find(score_filter).to_list(length=5000)

    score_by_sub = {}
    score_by_user = {}
    for sc in existing_scores:
        if sc.get("submission_id"):
            score_by_sub[str(sc["submission_id"])] = sc
        u_email = (sc.get("user_email") or sc.get("participant_id") or "").lower().strip()
        if u_email:
            score_by_user[u_email] = sc

    # Fetch COI skips
    coi_skips = await coi_skip_collection.find({
        "competition_id": str(comp_id),
        "judge_email": judge["email"]
    }).to_list(length=5000)
    coi_set = {str(c["submission_id"]) for c in coi_skips if c.get("submission_id")}

    # Fetch drafts for this round
    draft_filter: Dict[str, Any] = {
        "competition_id": str(comp_id),
        "judge_email": judge["email"]
    }
    if target_round == 1:
        draft_filter["$or"] = [{"round_number": 1}, {"round_number": {"$exists": False}}, {"round_number": None}]
    else:
        draft_filter["round_number"] = target_round

    drafts = await draft_score_collection.find(draft_filter).to_list(length=5000)
    draft_set = {str(d["submission_id"]) for d in drafts if d.get("submission_id")}

    # Collect all emails for batch joins
    all_emails = list({
        (s.get("user_email") or "").strip().lower()
        for s in subs if s.get("user_email")
    })

    # Batch Join 1: user_collection (name, full_name, profile_photo, phone, verification status)
    user_map = {}
    if all_emails:
        try:
            users = await user_collection.find(
                {"email": {"$in": all_emails}},
                {
                    "email": 1, "name": 1, "full_name": 1, "profile_photo": 1, "photo_url": 1, "avatar": 1, "phone": 1, "phone_number": 1,
                    "is_verified": 1, "is_id_verified": 1, "is_govt_id_verified": 1, "verified_badge": 1, "verified_tick": 1, "verification_status": 1, "kyc_status": 1
                }
            ).to_list(length=len(all_emails) * 2)
            for u in users:
                em = (u.get("email") or "").strip().lower()
                if em:
                    user_map[em] = u
        except Exception:
            pass

    # Batch Join 2: competition_registration_collection (registration_reference CRG-xxxxx, participant name, phone)
    reg_map = {}
    if all_emails:
        try:
            reg_query = {
                "user_email": {"$in": all_emails},
                "$or": [{"competition_id": str(comp_id)}]
            }
            if ObjectId.is_valid(comp_id):
                reg_query["$or"].append({"competition_id": ObjectId(comp_id)})
            regs = await competition_registration_collection.find(reg_query).to_list(length=len(all_emails) * 2)
            for r in regs:
                em = (r.get("user_email") or "").strip().lower()
                if em:
                    reg_map[em] = r
        except Exception:
            pass

    for s in subs:
        sid = str(s["_id"])
        s["_id"] = sid
        u_email = (s.get("user_email") or "").strip().lower()
        u_info = user_map.get(u_email, {})
        r_info = reg_map.get(u_email, {})

        # Resolve Verified Profile Status (Admin Manual Verification)
        is_user_verified = bool(
            u_info.get("is_verified")
            or u_info.get("is_id_verified")
            or u_info.get("is_govt_id_verified")
            or u_info.get("verified_badge")
            or u_info.get("verified_tick")
            or u_info.get("kyc_status") == "VERIFIED"
        )
        s["is_verified"] = is_user_verified
        s["is_id_verified"] = is_user_verified
        s["is_govt_id_verified"] = is_user_verified
        s["verified_badge"] = is_user_verified
        s["verified_tick"] = is_user_verified
        s["verification_status"] = "VERIFIED" if is_user_verified else u_info.get("verification_status", "NOT_VERIFIED")

        # 1. Resolve User Name / Full Name
        real_name = (
            s.get("user_name")
            or r_info.get("user_name")
            or u_info.get("full_name")
            or u_info.get("name")
            or r_info.get("participant_name")
            or (u_email.split("@")[0] if u_email else "Contestant")
        )
        s["user_name"] = real_name
        s["full_name"] = real_name
        s["name"] = real_name

        # 2. Resolve Profile Photo / Avatar
        photo = (
            u_info.get("profile_photo")
            or u_info.get("photo_url")
            or u_info.get("avatar")
            or r_info.get("profile_photo")
            or s.get("profile_photo")
            or ""
        )
        s["profile_photo"] = photo
        s["avatar"] = photo
        s["user_photo"] = photo

        # 3. Resolve Registration Reference (CRG-xxxxx) & Phone
        reg_ref = (
            r_info.get("registration_reference")
            or r_info.get("registration_number")
            or s.get("registration_reference")
            or s.get("registration_number")
            or ""
        )
        s["registration_number"] = reg_ref
        s["registration_reference"] = reg_ref
        s["reg_no"] = reg_ref

        phone = (
            r_info.get("user_phone")
            or u_info.get("phone_number")
            or u_info.get("phone")
            or s.get("user_phone")
            or ""
        )
        s["user_phone"] = phone
        s["phone"] = phone

        # 4. Resolve submission_url and media_url
        sub_url = extract_submission_url(s)
        s["submission_url"] = sub_url
        s["media_url"] = sub_url
        s["category"] = r_info.get("category") or s.get("category") or (comp_doc.get("category") if comp_doc else None) or "General"
        s["qualified_rounds"] = r_info.get("qualified_rounds") or [1]
        s["round_status"] = r_info.get("round_status", "QUALIFIED")

        # Format title and description
        s["title"] = s.get("title") or r_info.get("entry_title") or s.get("submission_title") or "Contestant Entry"
        s["description"] = s.get("description") or ""

        # Status & Scores
        sc = score_by_sub.get(sid) or (score_by_user.get(u_email) if u_email else None)
        if sc:
            s["is_scored"] = True
            s["has_scored"] = True
            s["is_locked"] = True
            s["status"] = "Scored"
            s["total_score"] = sc.get("total_score")
            s["my_score"] = sc.get("total_score")
            s["my_scores"] = sc.get("scores")
            s["my_comments"] = sc.get("comments")
            s["scored_at"] = sc.get("scored_at").isoformat() if hasattr(sc.get("scored_at"), "isoformat") else sc.get("scored_at")
        else:
            s["is_scored"] = False
            s["has_scored"] = False
            s["is_locked"] = False
            if sid in coi_set:
                s["status"] = "Skipped"
                s["is_skipped"] = True
            elif sid in draft_set:
                s["has_draft"] = True

        # Stage status & on-stage detection
        is_current = (bool(curr_sub_id and sid == curr_sub_id) or bool(curr_stage_email and u_email == curr_stage_email))
        s["is_current_performer"] = is_current
        s["on_stage"] = is_current
        s["stage_status"] = "ON_STAGE" if is_current else r_info.get("stage_status", "NOT_STARTED")

        # Attendance status integration
        is_p = bool(r_info.get("is_present", False) or r_info.get("attendance_status") == "PRESENT" or s.get("is_present"))
        s["is_present"] = is_p
        s["attendance_status"] = r_info.get("attendance_status", "PRESENT" if is_p else "ABSENT")
        s["attended_at"] = r_info.get("attended_at")

    # Ensure all registered participants for this competition appear in the judge's list
    existing_emails = {(s.get("user_email") or "").strip().lower() for s in subs if s.get("user_email")}

    comp_matches = [str(comp_id)]
    if ObjectId.is_valid(comp_id):
        comp_matches.append(ObjectId(comp_id))
    if comp_doc and comp_doc.get("_id"):
        comp_matches.append(comp_doc["_id"])
        comp_matches.append(str(comp_doc["_id"]))

    reg_find_query: Dict[str, Any] = {"competition_id": {"$in": comp_matches}}
    if target_round > 1:
        reg_find_query["qualified_rounds"] = target_round
        reg_find_query["round_status"] = {"$ne": "ELIMINATED"}
    else:
        # Contestant lineup after confirmation by admin after payment
        reg_find_query["$or"] = [
            {"status": {"$in": ["CONFIRMED", "REGISTERED", "ATTENDED"]}},
            {"payment_status": {"$in": ["PAID", "NOT_REQUIRED"]}},
            {"cash_status": "COLLECTED"},
            {"is_present": True}
        ]

    all_registered = await competition_registration_collection.find(
        reg_find_query
    ).sort([("stage_order", 1), ("registered_at", 1)]).to_list(length=5000)

    if not all_registered and target_round == 1:
        all_registered = await registration_collection.find({
            "$or": [
                {"activity_id": {"$in": comp_matches}},
                {"competition_id": {"$in": comp_matches}}
            ]
        }).sort([("created_at", 1)]).to_list(length=5000)

    if target_round > 1:
        qualified_emails_in_round = set(
            (r.get("user_email") or r.get("email") or "").strip().lower()
            for r in all_registered
            if (r.get("user_email") or r.get("email"))
        )
        qualified_ids_in_round = set(str(r["_id"]) for r in all_registered if r.get("_id"))
        subs = [
            s for s in subs
            if (s.get("user_email") or "").strip().lower() in qualified_emails_in_round
            or str(s.get("registration_id") or "") in qualified_ids_in_round
        ]

    # Batch pre-fetch any registered users not already in user_map
    missing_user_emails = list({
        (r.get("user_email") or r.get("email") or "").strip().lower()
        for r in all_registered
        if (r.get("user_email") or r.get("email") or "").strip().lower()
        and (r.get("user_email") or r.get("email") or "").strip().lower() not in user_map
    })
    if missing_user_emails:
        try:
            extra_users = await user_collection.find(
                {"email": {"$in": missing_user_emails}},
                {
                    "email": 1, "name": 1, "full_name": 1, "profile_photo": 1, "photo_url": 1, "avatar": 1, "phone": 1, "phone_number": 1,
                    "is_verified": 1, "is_id_verified": 1, "is_govt_id_verified": 1, "verified_badge": 1, "verified_tick": 1, "verification_status": 1, "kyc_status": 1
                }
            ).to_list(length=len(missing_user_emails) * 2)
            for u in extra_users:
                em = (u.get("email") or "").strip().lower()
                if em:
                    user_map[em] = u
        except Exception:
            pass

    for r in all_registered:
        r_em = (r.get("user_email") or r.get("email") or "").strip().lower()
        if r_em and r_em not in existing_emails:
            existing_emails.add(r_em)
            u_info = user_map.get(r_em, {})

            sc = score_by_user.get(r_em)

            is_user_verified = bool(
                u_info.get("is_verified")
                or u_info.get("is_id_verified")
                or u_info.get("is_govt_id_verified")
                or u_info.get("verified_badge")
                or u_info.get("verified_tick")
                or u_info.get("kyc_status") == "VERIFIED"
            )

            name = (
                r.get("user_name")
                or u_info.get("full_name")
                or u_info.get("name")
                or r.get("participant_name")
                or (r_em.split("@")[0].title() if r_em else "Contestant")
            )
            photo = (
                u_info.get("profile_photo")
                or u_info.get("photo_url")
                or u_info.get("avatar")
                or r.get("profile_photo")
                or ""
            )
            reg_ref = r.get("registration_reference") or f"CRG-{str(r['_id'])[:8]}"
            phone = r.get("user_phone") or u_info.get("phone_number") or u_info.get("phone") or ""

            is_curr = bool(curr_stage_email and r_em == curr_stage_email)
            stage_stat = "ON_STAGE" if is_curr else r.get("stage_status", "NOT_STARTED")

            subs.append({
                "_id": str(r["_id"]),
                "registration_id": str(r["_id"]),
                "competition_id": str(comp_id),
                "user_email": r_em,
                "user_name": name,
                "full_name": name,
                "name": name,
                "profile_photo": photo,
                "avatar": photo,
                "user_photo": photo,
                "registration_reference": reg_ref,
                "registration_number": reg_ref,
                "reg_no": reg_ref,
                "user_phone": phone,
                "phone": phone,
                "title": r.get("entry_title") or f"Performance - {name}",
                "description": "",
                "submission_url": "",
                "media_url": "",
                "status": "Registered",
                "is_verified": is_user_verified,
                "verified_badge": is_user_verified,
                "is_scored": bool(sc),
                "has_scored": bool(sc),
                "is_locked": bool(sc),
                "total_score": sc.get("total_score") if sc else None,
                "my_score": sc.get("total_score") if sc else None,
                "my_scores": sc.get("scores") if sc else {},
                "my_comments": sc.get("comments") if sc else None,
                "is_current_performer": is_curr,
                "on_stage": is_curr,
                "stage_status": stage_stat,
                "stage_order": r.get("stage_order", len(subs) + 1),
                "is_present": bool(r.get("is_present", False) or r.get("attendance_status") == "PRESENT"),
                "attendance_status": r.get("attendance_status", "PRESENT" if (r.get("is_present") or r.get("attendance_status") == "PRESENT") else "ABSENT"),
                "attended_at": r.get("attended_at"),
                "category": r.get("category") or (comp_doc.get("category") if comp_doc else None) or "General",
                "qualified_rounds": r.get("qualified_rounds", [1]),
                "round_status": r.get("round_status", "QUALIFIED"),
            })

    if target_round > 1:
        qualified_emails_in_round = set(
            (r.get("user_email") or r.get("email") or "").strip().lower()
            for r in all_registered
            if (r.get("user_email") or r.get("email"))
        )
        qualified_ids_in_round = set(str(r["_id"]) for r in all_registered if r.get("_id"))
        subs = [
            s for s in subs
            if s.get("round_status") != "ELIMINATED"
            and (
                target_round in (s.get("qualified_rounds") or [])
                or (s.get("user_email") or "").strip().lower() in qualified_emails_in_round
                or str(s.get("registration_id") or "") in qualified_ids_in_round
            )
        ]

    if category and category.strip():
        c_clean = category.strip().lower()
        subs = [x for x in subs if (x.get("category") or "").strip().lower() == c_clean]

    if only_present:
        subs = [x for x in subs if x.get("is_present")]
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

        subs.sort(key=lambda x: (
            _parse_ts(x.get("attended_at")),
            x.get("stage_order") if (x.get("stage_order") and x.get("stage_order") > 0) else float('inf')
        ))
        for s_idx, s_item in enumerate(subs, start=1):
            s_item["stage_order"] = s_idx

    return subs


@router.get("/{comp_id}/final-contestants")
async def list_final_present_contestants(
    comp_id: str,
    category: Optional[str] = Query(None),
    round_number: Optional[int] = Query(None),
    judge: dict = Depends(get_current_judge)
):
    """
    Returns the final confirmed list of PRESENT participants for judges on event day.
    This is the official lineup evaluated by judges for the specified round.
    """
    return await list_contestants(comp_id=comp_id, category=category, only_present=True, round_number=round_number, judge=judge)


@router.get("/{comp_id}/rounds")
async def get_judge_competition_rounds(
    comp_id: str,
    judge: dict = Depends(get_current_judge)
):
    """
    Judges inspect the multi-round sequence and active round for an assigned competition.
    """
    await verify_judge_assignment(judge["email"], comp_id)
    return await CompetitionRoundService.get_rounds(comp_id)


@router.get("/{comp_id}/rounds/{round_number}/leaderboard")
async def get_judge_round_leaderboard(
    comp_id: str,
    round_number: int,
    category: Optional[str] = Query(None),
    judge: dict = Depends(get_current_judge)
):
    """
    Judges view the independent leaderboard for a specific competition round (1st, 2nd, 3rd rankings).
    """
    await verify_judge_assignment(judge["email"], comp_id)
    return await CompetitionRoundService.get_round_leaderboard(comp_id, round_number=round_number, category=category)


# ══════════════════════════════════════════════
# 2. SESSION PIN VERIFICATION
# ══════════════════════════════════════════════

@router.post("/{comp_id}/verify-pin")
async def verify_pin(comp_id: str, req: SessionPINReq, judge: dict = Depends(get_current_judge)):
    """Judge submits the PIN to unlock scoring for this live session."""
    await verify_judge_assignment(judge["email"], comp_id)
    clean_cid = str(comp_id).strip()
    comp_matches = [clean_cid]
    if ObjectId.is_valid(clean_cid):
        comp_matches.append(ObjectId(clean_cid))

    session = await judging_session_collection.find_one({
        "competition_id": {"$in": comp_matches}, "status": "OPEN"
    })
    if not session:
        raise HTTPException(status_code=404, detail="No active judging session for this competition.")
    if not session.get("pin"):
        return {"message": "This session does not require a PIN."}
    if str(session["pin"]).strip() != str(req.pin).strip():
        raise HTTPException(status_code=403, detail="Incorrect PIN.")

    clean_email = (judge.get("email") or "").strip().lower()
    await judging_session_collection.update_one(
        {"_id": session["_id"]},
        {"$addToSet": {"verified_judges": clean_email}}
    )
    return {"message": "PIN verified. You can now score contestants."}

# ══════════════════════════════════════════════
# 3. AUTO-SAVE DRAFT SCORES
# ══════════════════════════════════════════════

@router.post("/{comp_id}/contestants/{submission_id}/draft")
async def save_draft_score(comp_id: str, submission_id: str, req: DraftScoreReq, judge: dict = Depends(get_current_judge)):
    """Auto-saves partial scores as a draft. Strictly blocked if already officially scored."""
    await verify_judge_assignment(judge["email"], comp_id)

    # Check if participant has already been officially scored
    submission = await competition_submission_collection.find_one({
        "_id": ObjectId(submission_id) if ObjectId.is_valid(submission_id) else submission_id
    })
    participant_email = (submission.get("user_email") or "").strip() if submission else ""

    score_query = {
        "competition_id": str(comp_id),
        "judge_email": judge["email"],
        "$or": [{"submission_id": str(submission_id)}]
    }
    if ObjectId.is_valid(submission_id):
        score_query["$or"].append({"submission_id": ObjectId(submission_id)})
    if participant_email:
        score_query["$or"].extend([
            {"participant_id": participant_email},
            {"user_email": participant_email}
        ])

    already_scored = await judge_score_collection.find_one(score_query)
    if already_scored:
        raise HTTPException(
            status_code=400,
            detail="Official score has already been submitted for this participant in this competition. Drafts cannot be saved."
        )

    doc = {
        "competition_id": str(comp_id),
        "submission_id": str(submission_id),
        "judge_email": judge["email"],
        "scores": req.scores,
        "comments": req.comments,
        "updated_at": datetime.now(timezone.utc)
    }
    await draft_score_collection.update_one(
        {"competition_id": str(comp_id), "submission_id": str(submission_id), "judge_email": judge["email"]},
        {"$set": doc},
        upsert=True
    )
    return {"message": "Draft saved."}

@router.get("/{comp_id}/contestants/{submission_id}/draft")
async def get_draft_score(comp_id: str, submission_id: str, judge: dict = Depends(get_current_judge)):
    """Retrieves a previously saved draft or official score for this submission."""
    await verify_judge_assignment(judge["email"], comp_id)

    # First check if an official score was already submitted
    submission = await competition_submission_collection.find_one({
        "_id": ObjectId(submission_id) if ObjectId.is_valid(submission_id) else submission_id
    })
    participant_email = (submission.get("user_email") or "").strip() if submission else ""

    score_query = {
        "competition_id": str(comp_id),
        "judge_email": judge["email"],
        "$or": [{"submission_id": str(submission_id)}]
    }
    if ObjectId.is_valid(submission_id):
        score_query["$or"].append({"submission_id": ObjectId(submission_id)})
    if participant_email:
        score_query["$or"].extend([
            {"participant_id": participant_email},
            {"user_email": participant_email}
        ])

    already_scored = await judge_score_collection.find_one(score_query)
    if already_scored:
        return {
            "message": "Official score has already been submitted for this participant.",
            "scores": already_scored.get("scores", {}),
            "total_score": already_scored.get("total_score", 0.0),
            "comments": already_scored.get("comments"),
            "is_locked": True,
            "is_scored": True,
            "already_scored": True,
            "scored_at": already_scored.get("scored_at").isoformat() if hasattr(already_scored.get("scored_at"), "isoformat") else already_scored.get("scored_at")
        }

    draft = await draft_score_collection.find_one({
        "competition_id": str(comp_id), "submission_id": str(submission_id), "judge_email": judge["email"]
    })
    if not draft:
        return {"message": "No draft found.", "scores": {}, "comments": None, "is_locked": False, "is_scored": False}
    draft["_id"] = str(draft["_id"])
    draft["is_locked"] = False
    draft["is_scored"] = False
    return draft

# ══════════════════════════════════════════════
# 4. COI / SKIP CONTESTANT
# ══════════════════════════════════════════════

@router.post("/{comp_id}/contestants/{submission_id}/skip")
async def skip_contestant(comp_id: str, submission_id: str, req: COISkipReq, judge: dict = Depends(get_current_judge)):
    """Judge declares Conflict of Interest and skips scoring this contestant."""
    await verify_judge_assignment(judge["email"], comp_id)

    submission = await competition_submission_collection.find_one({
        "_id": ObjectId(submission_id) if ObjectId.is_valid(submission_id) else submission_id
    })
    participant_email = (submission.get("user_email") or "").strip() if submission else ""

    score_query = {
        "competition_id": str(comp_id),
        "judge_email": judge["email"],
        "$or": [{"submission_id": str(submission_id)}]
    }
    if ObjectId.is_valid(submission_id):
        score_query["$or"].append({"submission_id": ObjectId(submission_id)})
    if participant_email:
        score_query["$or"].extend([
            {"participant_id": participant_email},
            {"user_email": participant_email}
        ])

    already_scored = await judge_score_collection.find_one(score_query)
    if already_scored:
        raise HTTPException(
            status_code=400,
            detail="You have already submitted an official score for this participant. Cannot declare COI or skip."
        )

    doc = {
        "competition_id": str(comp_id),
        "submission_id": str(submission_id),
        "judge_email": judge["email"],
        "reason": req.reason,
        "skipped_at": datetime.now(timezone.utc)
    }
    await coi_skip_collection.update_one(
        {"competition_id": str(comp_id), "submission_id": str(submission_id), "judge_email": judge["email"]},
        {"$set": doc},
        upsert=True
    )
    return {"message": "Contestant skipped due to Conflict of Interest."}

# ══════════════════════════════════════════════
# 5. FINAL SCORE SUBMISSION (with WebSocket broadcast)
# ══════════════════════════════════════════════

@router.post("/submissions/{submission_id}/scores")
async def submit_score(submission_id: str, req: ScoreReq, judge: dict = Depends(get_current_judge)):
    """
    Submits final official scores.
    STRICT ENFORCEMENT: A participant can only be scored once per judge in a competition.
    Subsequent scoring attempts for the same participant are strictly rejected.
    Supports both uploaded `competition_submissions._id` and live/offline `competition_registrations._id`.
    """
    clean_sid = str(submission_id).strip()
    sub_id = ObjectId(clean_sid) if ObjectId.is_valid(clean_sid) else None
    id_variants: List[Any] = dedupe_id_variants([clean_sid, sub_id])
    if not id_variants:
        raise HTTPException(status_code=400, detail="Invalid submission ID")

    submission = await competition_submission_collection.find_one({"_id": {"$in": id_variants}})
    comp_id = str(submission["competition_id"]) if submission and submission.get("competition_id") else ""

    if not submission:
        # Contestants who registered for live/offline performances without uploading audio/video
        # are listed under their registration `_id` in `/judge/{comp_id}/contestants`.
        reg = await competition_registration_collection.find_one({"_id": {"$in": id_variants}})
        is_legacy_reg = False
        if not reg:
            reg = await registration_collection.find_one({"_id": {"$in": id_variants}})
            is_legacy_reg = bool(reg)
        if not reg:
            raise HTTPException(status_code=404, detail="Submission not found")

        comp_id = str(reg.get("competition_id") or reg.get("activity_id") or "").strip()
        if not comp_id:
            raise HTTPException(status_code=404, detail="Competition not found")

        await verify_judge_assignment(judge["email"], comp_id)
        reg_email = (reg.get("user_email") or reg.get("email") or "").strip().lower()
        comp_matches = dedupe_id_variants([comp_id, ObjectId(comp_id) if ObjectId.is_valid(comp_id) else None])

        # Reuse an existing submission for this participant if one was uploaded meanwhile
        if reg_email:
            submission = await competition_submission_collection.find_one({
                "competition_id": {"$in": comp_matches},
                "user_email": {"$regex": f"^{re.escape(reg_email)}$", "$options": "i"},
            })

        if not submission:
            now_utc = datetime.now(timezone.utc)
            stub_doc = {
                "competition_id": comp_id,
                "user_email": reg_email,
                "user_name": reg.get("user_name") or reg.get("participant_name") or reg.get("name"),
                "category": reg.get("category") or "General",
                "registration_id": str(reg["_id"]),
                "files": {},
                "status": SubmissionStatus.APPROVED.value,
                "is_stage_placeholder": True,
                "submitted_at": now_utc,
                "updated_at": now_utc,
            }
            ins_res = await competition_submission_collection.insert_one(stub_doc)
            stub_doc["_id"] = ins_res.inserted_id
            submission = stub_doc

            target_reg_col = registration_collection if is_legacy_reg else competition_registration_collection
            await target_reg_col.update_one(
                {"_id": reg["_id"]},
                {"$set": {"submission_id": str(ins_res.inserted_id), "updated_at": now_utc}},
            )
    else:
        await verify_judge_assignment(judge["email"], comp_id)

    resolved_sub_oid = submission["_id"]
    resolved_sub_id = str(resolved_sub_oid)
    comp_matches_sess = dedupe_id_variants([comp_id, ObjectId(comp_id) if ObjectId.is_valid(comp_id) else None])

    # Check if session-based judging is active
    session = await judging_session_collection.find_one({
        "competition_id": {"$in": comp_matches_sess},
        "status": "OPEN",
    })
    if session and session.get("pin"):
        if judge["email"] not in session.get("verified_judges", []):
            raise HTTPException(status_code=403, detail="You must verify the session PIN before scoring.")

    if str(submission.get("status") or "").upper() in ["REJECTED", "DISQUALIFIED", "ELIMINATED", "DRAFT"]:
        raise HTTPException(status_code=400, detail="Submission is not in a scorable state.")

    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"_id": comp_id})
    if not comp:
        comp = await competition_collection.find_one({"id": comp_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")
        
    if not comp.get("judge_scoring_enabled", False):
        raise HTTPException(status_code=400, detail="Judge scoring is disabled for this competition.")
        
    if comp.get("judging_status", "OPEN") == "CLOSED":
        raise HTTPException(status_code=400, detail="Judging phase is closed for this competition.")

    # Check COI skip
    coi_sub_ids = dedupe_id_variants([clean_sid, resolved_sub_id])
    coi = await coi_skip_collection.find_one({
        "competition_id": comp_id,
        "submission_id": {"$in": coi_sub_ids},
        "judge_email": judge["email"],
    })
    if coi:
        raise HTTPException(status_code=400, detail="You have declared COI for this contestant. Cannot score.")

    # ══════════════════════════════════════════════
    # STRICT SINGLE-SCORE ENFORCEMENT PER ROUND
    # Once a participant has been scored by this judge for this round, they CANNOT be scored again in the same round!
    # If the participant advances to subsequent rounds, they can be scored in each subsequent round.
    # ══════════════════════════════════════════════
    target_round = req.round_number or int(comp.get("current_round") or 1)
    participant_email = (submission.get("user_email") or "").strip()

    sub_matches: List[Dict[str, Any]] = [
        {"submission_id": resolved_sub_id},
        {"submission_id": resolved_sub_oid},
        {"submission_id": clean_sid},
    ]
    if sub_id:
        sub_matches.append({"submission_id": sub_id})
    if participant_email:
        sub_matches.extend([
            {"participant_id": participant_email},
            {"user_email": participant_email}
        ])

    score_query: Dict[str, Any] = {
        "competition_id": comp_id,
        "judge_email": judge["email"]
    }
    if target_round == 1:
        score_query["$and"] = [
            {"$or": [{"round_number": 1}, {"round_number": {"$exists": False}}, {"round_number": None}]},
            {"$or": sub_matches}
        ]
    else:
        score_query["round_number"] = target_round
        score_query["$or"] = sub_matches

    existing_score = await judge_score_collection.find_one(score_query)
    if existing_score:
        raise HTTPException(
            status_code=400,
            detail=f"You have already submitted an official score for this participant in Round {target_round} of this competition. Each participant can only be scored once per round."
        )

    # Validate scores against criteria
    criteria = comp.get("judging_criteria", [])
    if not criteria:
        criteria = [{"name": k, "max_score": 100.0, "weight": 1.0} for k in req.scores.keys()] or [{"name": "Overall", "max_score": 100.0, "weight": 1.0}]
    valid_names = {c["name"]: c.get("max_score", 100.0) for c in criteria}

    total_score = 0.0
    for crit_name, score_val in req.scores.items():
        if crit_name not in valid_names:
            raise HTTPException(status_code=400, detail=f"Unknown criterion: {crit_name}")
        if score_val < 0 or score_val > valid_names[crit_name]:
            raise HTTPException(status_code=400, detail=f"Score {score_val} for {crit_name} out of bounds (0-{valid_names[crit_name]}).")
        weight = next((c.get("weight", 1.0) for c in criteria if c["name"] == crit_name), 1.0)
        total_score += (score_val * weight)

    doc = {
        "submission_id": resolved_sub_id,
        "competition_id": comp_id,
        "round_number": target_round,
        "participant_id": participant_email,
        "user_email": participant_email,
        "judge_email": judge["email"],
        "judge_id": str(judge.get("_id") or judge.get("email")),
        "scores": req.scores,
        "total_score": total_score,
        "comments": req.comments,
        "scored_at": datetime.now(timezone.utc),
        "is_locked": True,
        "is_final": True,
        "status": "SUBMITTED"
    }

    await judge_score_collection.update_one(
        {"submission_id": resolved_sub_id, "judge_email": judge["email"], "round_number": target_round},
        {"$set": doc},
        upsert=True
    )

    # Mark submission with scored_by_judges
    await competition_submission_collection.update_one(
        {"_id": resolved_sub_oid},
        {"$addToSet": {"scored_by_judges": judge["email"]}}
    )

    # Delete draft after final submission (draft may have been keyed by reg_id or resolved submission_id)
    await draft_score_collection.delete_many({
        "competition_id": comp_id,
        "submission_id": {"$in": dedupe_id_variants([clean_sid, resolved_sub_id])},
        "judge_email": judge["email"],
    })

    # ── WebSocket & SSE: Broadcast real-time update with live recalculated leaderboard ──
    leaderboard_data = []
    category_lbs = {}
    is_pub = False
    try:
        from app.core.cache import FastCache
        FastCache.delete(f"pub_lb_{comp_id}")
        round_lb = await CompetitionRoundService.get_round_leaderboard(comp_id=comp_id, round_number=target_round)
        is_pub = bool(round_lb.get("score_visible_for_public", False))
        if is_pub:
            leaderboard_data = round_lb.get("leaderboard", [])
            category_lbs = round_lb.get("category_leaderboards", {})
    except Exception as e:
        import logging
        logging.getLogger("eventora.judge").error(f"Live round leaderboard calculation error: {e}")

    await ws_manager.broadcast_to_competition(comp_id, {
        "event": "score_submitted",
        "type": "LEADERBOARD_UPDATED",
        "competition_id": comp_id,
        "submission_id": str(submission_id),
        "participant_id": participant_email,
        "user_email": participant_email,
        "judge_email": judge["email"],
        "total_score": total_score if is_pub else None,
        "round_number": target_round,
        "score_visible_for_public": is_pub,
        "is_published": is_pub,
        "leaderboard": leaderboard_data if is_pub else [],
        "category_leaderboards": category_lbs if is_pub else {},
        "timestamp": datetime.now(timezone.utc).isoformat()
    })

    return {
        "message": "Official score submitted successfully",
        "total_score": total_score,
        "is_locked": True,
        "participant_id": participant_email
    }


@router.post("/{comp_id}/scores")
async def submit_competition_score(
    comp_id: str,
    req: ScoreReq,
    judge: dict = Depends(get_current_judge)
):
    """
    Submits score directly for a competition contestant (by participant_id / registration_id / email / submission_id).
    Enforces single score per judge per round.
    Ideal for offline stage performances and multi-round evaluations.
    """
    pid = (req.participant_id or "").strip()
    if not pid:
        raise HTTPException(status_code=400, detail="participant_id is required.")

    comp = await CompetitionRoundService.get_competition_or_404(comp_id)
    c_str = str(comp["_id"])
    c_matches = CompetitionRoundService._get_comp_matches(c_str, comp)

    await verify_judge_assignment(judge["email"], c_str)

    if not comp.get("judge_scoring_enabled", False):
        raise HTTPException(status_code=400, detail="Judge scoring is disabled for this competition.")
    if comp.get("judging_status", "OPEN") == "CLOSED":
        raise HTTPException(status_code=400, detail="Judging phase is closed for this competition.")

    sub_conditions: List[Dict[str, Any]] = [{"user_email": pid}, {"_id": pid}]
    if ObjectId.is_valid(pid):
        sub_conditions.append({"_id": ObjectId(pid)})
    submission = await competition_submission_collection.find_one({
        "competition_id": {"$in": c_matches},
        "$or": sub_conditions
    })

    participant_email = ""
    sub_id_str = ""
    if submission:
        participant_email = (submission.get("user_email") or "").strip()
        sub_id_str = str(submission["_id"])
    else:
        reg_conditions: List[Dict[str, Any]] = [{"user_email": pid}, {"email": pid}, {"_id": pid}]
        if ObjectId.is_valid(pid):
            reg_conditions.append({"_id": ObjectId(pid)})
        reg = await competition_registration_collection.find_one({
            "competition_id": {"$in": c_matches},
            "$or": reg_conditions
        })
        if not reg:
            reg = await registration_collection.find_one({
                "$or": [{"activity_id": {"$in": c_matches}}, {"competition_id": {"$in": c_matches}}],
                "$or": [{"user_email": pid}, {"email": pid}]
            })
        if not reg:
            raise HTTPException(status_code=404, detail="Contestant not found in this competition.")
        participant_email = (reg.get("user_email") or reg.get("email") or pid).strip()
        sub_id_str = str(reg["_id"])

    target_round = req.round_number or int(comp.get("current_round") or 1)

    sub_matches: List[Dict[str, Any]] = [{"participant_id": participant_email}, {"user_email": participant_email}]
    if sub_id_str:
        sub_matches.append({"submission_id": sub_id_str})
        if ObjectId.is_valid(sub_id_str):
            sub_matches.append({"submission_id": ObjectId(sub_id_str)})

    score_query: Dict[str, Any] = {
        "competition_id": {"$in": c_matches},
        "judge_email": judge["email"]
    }
    if target_round == 1:
        score_query["$and"] = [
            {"$or": [{"round_number": 1}, {"round_number": {"$exists": False}}, {"round_number": None}]},
            {"$or": sub_matches}
        ]
    else:
        score_query["round_number"] = target_round
        score_query["$or"] = sub_matches

    existing_score = await judge_score_collection.find_one(score_query)
    if existing_score:
        raise HTTPException(
            status_code=400,
            detail=f"You have already submitted an official score for this participant in Round {target_round} of this competition. Each participant can only be scored once per round."
        )

    criteria = comp.get("judging_criteria", [])
    if not criteria:
        criteria = [{"name": k, "max_score": 100.0, "weight": 1.0} for k in req.scores.keys()] or [{"name": "Overall", "max_score": 100.0, "weight": 1.0}]
    valid_names = {c["name"]: c.get("max_score", 100.0) for c in criteria}

    total_score = 0.0
    for crit_name, score_val in req.scores.items():
        if crit_name not in valid_names:
            raise HTTPException(status_code=400, detail=f"Unknown criterion: {crit_name}")
        if score_val < 0 or score_val > valid_names[crit_name]:
            raise HTTPException(status_code=400, detail=f"Score {score_val} for {crit_name} out of bounds (0-{valid_names[crit_name]}).")
        weight = next((c.get("weight", 1.0) for c in criteria if c["name"] == crit_name), 1.0)
        total_score += (score_val * weight)

    doc = {
        "submission_id": sub_id_str,
        "competition_id": c_str,
        "round_number": target_round,
        "participant_id": participant_email,
        "user_email": participant_email,
        "judge_email": judge["email"],
        "judge_id": str(judge.get("_id") or judge.get("email")),
        "scores": req.scores,
        "total_score": total_score,
        "comments": req.comments or req.feedback,
        "feedback": req.feedback or req.comments,
        "scored_at": datetime.now(timezone.utc),
        "is_locked": True,
        "is_final": True,
        "status": "SUBMITTED"
    }

    # Atomic idempotent score upsert - prevents duplicate score entries under rapid double clicks
    await judge_score_collection.update_one(
        {
            "competition_id": c_str,
            "judge_email": judge["email"],
            "round_number": target_round,
            "$or": sub_matches
        },
        {"$set": doc},
        upsert=True
    )

    if submission:
        await competition_submission_collection.update_one(
            {"_id": submission["_id"]},
            {"$addToSet": {"scored_by_judges": judge["email"]}}
        )

    # ── WebSocket & SSE: Broadcast real-time update with live recalculated leaderboard ──
    leaderboard_data = []
    category_lbs = {}
    is_pub = False
    try:
        from app.core.cache import FastCache
        FastCache.delete(f"pub_lb_{c_str}")
        round_lb = await CompetitionRoundService.get_round_leaderboard(comp_id=c_str, round_number=target_round)
        is_pub = bool(round_lb.get("score_visible_for_public", False))
        if is_pub:
            leaderboard_data = round_lb.get("leaderboard", [])
            category_lbs = round_lb.get("category_leaderboards", {})
    except Exception as e:
        import logging
        logging.getLogger("eventora.judge").error(f"Live round leaderboard calculation error: {e}")

    await ws_manager.broadcast_to_competition(c_str, {
        "event": "score_submitted",
        "type": "LEADERBOARD_UPDATED",
        "competition_id": c_str,
        "submission_id": sub_id_str,
        "participant_id": participant_email,
        "user_email": participant_email,
        "judge_email": judge["email"],
        "total_score": total_score if is_pub else None,
        "round_number": target_round,
        "score_visible_for_public": is_pub,
        "is_published": is_pub,
        "leaderboard": leaderboard_data if is_pub else [],
        "category_leaderboards": category_lbs if is_pub else {},
        "timestamp": datetime.now(timezone.utc).isoformat()
    })

    return {
        "message": "Official score submitted successfully",
        "total_score": total_score,
        "is_locked": True,
        "participant_id": participant_email,
        "round_number": target_round
    }


# ══════════════════════════════════════════════
# 6. JUDGE FEEDBACK FOR CONTESTANTS
# ══════════════════════════════════════════════

@router.post("/{comp_id}/contestants/{submission_id}/feedback")
async def submit_feedback(comp_id: str, submission_id: str, req: JudgeFeedbackReq, judge: dict = Depends(get_current_judge)):
    """Judge submits text or audio feedback for a contestant."""
    await verify_judge_assignment(judge["email"], comp_id)
    doc = {
        "competition_id": comp_id,
        "submission_id": submission_id,
        "judge_email": judge["email"],
        "judge_name": judge.get("full_name", judge["email"]),
        "text_feedback": req.text_feedback,
        "audio_feedback_url": req.audio_feedback_url,
        "submitted_at": datetime.now(timezone.utc)
    }
    await judge_feedback_collection.update_one(
        {"competition_id": comp_id, "submission_id": submission_id, "judge_email": judge["email"]},
        {"$set": doc},
        upsert=True
    )
    return {"message": "Feedback submitted successfully."}

# ══════════════════════════════════════════════
# 7. JUDGE PROGRESS VIEW
# ══════════════════════════════════════════════

@router.get("/{comp_id}/my-progress")
async def my_progress(comp_id: str, judge: dict = Depends(get_current_judge)):
    """Shows this judge how many contestants they have scored, skipped, or have pending."""
    await verify_judge_assignment(judge["email"], comp_id)

    sub_query = {
        "$or": [{"competition_id": str(comp_id)}],
        "status": {"$in": [SubmissionStatus.SUBMITTED.value, SubmissionStatus.APPROVED.value, "Scored"]}
    }
    if ObjectId.is_valid(comp_id):
        sub_query["$or"].append({"competition_id": ObjectId(comp_id)})

    total_subs = await competition_submission_collection.count_documents(sub_query)
    scored = await judge_score_collection.count_documents({
        "competition_id": str(comp_id), "judge_email": judge["email"]
    })
    skipped = await coi_skip_collection.count_documents({
        "competition_id": str(comp_id), "judge_email": judge["email"]
    })
    drafts = await draft_score_collection.count_documents({
        "competition_id": str(comp_id), "judge_email": judge["email"]
    })

    return {
        "total_contestants": total_subs,
        "scored": scored,
        "skipped_coi": skipped,
        "drafts_in_progress": drafts,
        "pending": max(0, total_subs - scored - skipped),
        "completion_pct": round((scored + skipped) / total_subs * 100, 1) if total_subs > 0 else 0
    }

# ══════════════════════════════════════════════
# 8. LIVE STAGE JUDGE PANEL ENDPOINTS
# ══════════════════════════════════════════════

@router.get("/{comp_id}/live-stage")
@router.get("/{comp_id}/current-performer")
async def get_judge_live_stage_card(comp_id: str, judge: dict = Depends(get_current_judge)):
    """
    Returns the real-time stage card for the judge panel:
    - Current active performer on stage (name, photo, registration reference, performance title)
    - Submission ID (ready for scoring)
    - Full judging criteria with max scores and weights
    - Current judge's scoring status (has_scored, my_scores, total_score, comments, is_locked)
    """
    await verify_judge_assignment(judge["email"], comp_id)
    return await CompetitionStageService.get_judge_stage_card(comp_id, judge["email"])


@router.post("/{comp_id}/live-stage/score")
async def score_current_stage_performer(
    comp_id: str,
    req: ScoreReq,
    judge: dict = Depends(get_current_judge)
):
    """
    Directly submits official scores for the participant currently on stage.
    Ensures seamless one-click scoring from the judge's live stage card.
    """
    await verify_judge_assignment(judge["email"], comp_id)

    stage_state = await CompetitionStageService.get_stage_state(comp_id)
    if stage_state.get("stage_status") not in ["LIVE", "ON_STAGE"] or not stage_state.get("current_performer"):
        raise HTTPException(
            status_code=400,
            detail="No participant is currently performing on stage to score."
        )

    curr = stage_state["current_performer"]
    sub_id = curr.get("submission_id")
    if not sub_id:
        sub = await CompetitionStageService.get_or_create_submission(
            comp_id=comp_id,
            user_email=curr.get("user_email", ""),
            user_name=curr.get("user_name", ""),
            reg_id=curr.get("registration_id")
        )
        sub_id = sub["submission_id"]

    return await submit_score(submission_id=str(sub_id), req=req, judge=judge)
