from pydantic import BaseModel
from fastapi import status, APIRouter, Depends, HTTPException, BackgroundTasks, UploadFile, File, Form, Query, Body, Header
from bson import ObjectId
from app.api.deps import get_current_user, get_current_user_allow_incomplete
from app.core.database import (
    competition_collection, 
    competition_registration_collection,
    competition_submission_collection,
    registration_collection,
    user_collection,
)
from app.schemas.booking import PaymentStatus
from app.schemas.competition import (
    RegistrationStatus,
    SubmissionStatus,
    CompetitionRegisterReq,
    parse_age_limit,
)
from app.services.payment import PaymentService
from app.core.idempotency import IdempotencyManager
from app.core.transactions import database_transaction
from app.services.payment_reconciliation import PaymentReconciliationService
from datetime import datetime, timezone, date
from typing import Optional, Any, Dict, List
import asyncio
import uuid
import os
import json
import re
import tempfile

from app.services.audio_validator import (
    AudioValidator,
    ALLOWED_AUDIO_EXTENSIONS,
    STRICT_VIDEO_EXTENSIONS,
    VIDEO_EXTENSIONS,
    WEB_UNSAFE_IMAGE_EXTENSIONS,
    MAX_VIDEO_UPLOAD_MB,
    MAX_IMAGE_UPLOAD_MB,
    ALLOWED_IMAGE_EXTENSIONS,
)
from app.services.cloudinary_srv import upload_image, upload_audio, upload_video
from app.core.profile_lifecycle import check_profile_completion, assert_dob_modification_allowed
from app.services.competition_lifecycle import (
    assert_registration_allowed,
    evaluate_competition_registration_status,
    evaluate_submission_publish_eligibility,
    evaluate_voting_window,
    ci_email_eq,
)
from app.services.competition_submission_config import enrich_competition_submission_config
from app.services.competition_stage_service import CompetitionStageService
from app.core.cache import FastCache
from app.core.websocket import ws_manager
from app.services.share_service import ShareService
from app.schemas.share import ShareLinkResponse

async def _spool_upload_to_temp_file(
    file_obj: UploadFile,
    field_name: str,
    max_size_mb: float,
) -> tempfile.SpooledTemporaryFile:
    """
    Streams UploadFile in 1 MB chunks into a SpooledTemporaryFile (spools to disk above 8 MB)
    so large video/audio uploads never exhaust Render's 512 MB RAM, while enforcing max_size_mb.
    """
    await file_obj.seek(0)
    max_bytes = int(max(float(max_size_mb or 25.0), 1.0) * 1024 * 1024)
    spooled = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    total_bytes = 0
    chunk_size = 1024 * 1024

    try:
        while True:
            chunk = await file_obj.read(chunk_size)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"Uploaded file for '{field_name}' exceeds maximum allowed size of {int(max_size_mb)} MB.",
                )
            spooled.write(chunk)

        if total_bytes == 0:
            raise HTTPException(
                status_code=400,
                detail=f"Uploaded file for '{field_name}' is empty.",
            )

        spooled.seek(0)
        return spooled
    except Exception:
        spooled.close()
        raise


router = APIRouter()


def safe_object_id(id_str: str) -> Optional[ObjectId]:
    """Safely converts a string to a BSON ObjectId, returning None on invalid format."""
    if not id_str:
        return None
    try:
        return ObjectId(str(id_str).strip())
    except Exception:
        return None


def extract_fee(comp_dict: Optional[dict], fallback_fee: float = 0.0, category_name: Optional[str] = None) -> float:
    """
    Safely extracts the fee/price from a competition dictionary.
    First checks if the matched category has a category-specific price/entry_fee/fee/participation_fee.
    Falls back to competition-level fee fields.
    """
    if not comp_dict:
        return max(0.0, float(fallback_fee or 0.0))

    # 1. Check category-specific price if category_name is provided
    if category_name and comp_dict.get("categories"):
        cat_clean = str(category_name).strip().lower()
        matched_cat = next(
            (c for c in comp_dict.get("categories", [])
             if isinstance(c, dict) and str(c.get("name") or "").strip().lower() == cat_clean),
            None
        )
        if matched_cat:
            for k in ("price", "entry_fee", "fee", "participation_fee"):
                v = matched_cat.get(k)
                if v is not None:
                    try:
                        return max(0.0, float(v))
                    except (ValueError, TypeError):
                        continue

    # 2. Fall back to competition-level fee
    for k in ("participation_fee", "fee", "entry_fee", "price"):
        v = comp_dict.get(k)
        if v is not None:
            try:
                return max(0.0, float(v))
            except (ValueError, TypeError):
                continue

    return max(0.0, float(fallback_fee or 0.0))


def calculate_age(dob_val: Any) -> int:
    """Calculates age safely from string (YYYY-MM-DD, DD-MM-YYYY, DD/MM/YYYY, or ISO), date, or datetime object."""
    if not dob_val:
        return -1
    try:
        dob = None
        if isinstance(dob_val, datetime):
            dob = dob_val
        elif isinstance(dob_val, date):
            dob = datetime(dob_val.year, dob_val.month, dob_val.day)
        else:
            s = str(dob_val).strip()
            iso_match = re.search(r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})', s)
            if iso_match:
                y, m, d = int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))
                dob = datetime(y, m, d)
            else:
                dmy_match = re.search(r'(\d{1,2})[-/](\d{1,2})[-/](\d{4})', s)
                if dmy_match:
                    d, m, y = int(dmy_match.group(1)), int(dmy_match.group(2)), int(dmy_match.group(3))
                    dob = datetime(y, m, d)
                else:
                    return -1
        today = datetime.now(timezone.utc)
        age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
        return age
    except Exception:
        return -1


@router.get("/v1/competitions/by-category")
async def get_competitions_grouped_by_category(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    """Returns published competitions grouped by category with pagination and caching."""
    async def _f():
        comps = await competition_collection.find({"is_published": True}).sort("created_at", -1).skip(skip).limit(limit).to_list(length=limit)
        by_cat: Dict[str, List[Dict[str, Any]]] = {}
        for c in comps:
            c["_id"] = str(c["_id"])
            reg_eval = evaluate_competition_registration_status(c)
            c["registration_status"] = reg_eval["registration_status"]
            c["is_registration_open"] = reg_eval["is_registration_open"]
            c["can_register"] = reg_eval["can_register"]
            enrich_competition_submission_config(c)
            ShareService.enrich_competition(c)
            
            cats = [cat.get("name") for cat in c.get("categories", []) if isinstance(cat, dict) and cat.get("name")]
            if not cats and c.get("category"):
                cats = [c["category"]]
            if not cats:
                cats = ["General"]
                
            for cat_name in cats:
                by_cat.setdefault(cat_name, []).append(c)
                
        return {
            "categories": list(by_cat.keys()),
            "by_category": by_cat,
            "grouped": [{"category": k, "count": len(v), "competitions": v} for k, v in by_cat.items()],
            "skip": skip,
            "limit": limit,
        }
    return await FastCache.cached_or_fetch(f"adv_comps_bycat_{skip}_{limit}", 20, _f)


@router.get("/v1/competitions/{comp_id}")
async def get_competition_by_id(comp_id: str):
    """Fetch single competition details with real-time registration status and configured submission fields."""
    c_id = safe_object_id(comp_id)
    if not c_id:
        raise HTTPException(status_code=400, detail="Invalid competition ID format.")
    comp = await competition_collection.find_one({"_id": c_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")
    comp["_id"] = str(comp["_id"])
    
    # Enrich with real-time dynamic registration lifecycle status
    lifecycle_status = evaluate_competition_registration_status(comp)
    comp["registration_status"] = lifecycle_status["registration_status"]
    comp["is_registration_open"] = lifecycle_status["is_registration_open"]
    comp["can_register"] = lifecycle_status["can_register"]
    comp["registration_reason"] = lifecycle_status["reason"]

    # Enrich with real-time voting window & publish eligibility
    v_eval = evaluate_voting_window(comp)
    p_eval = evaluate_submission_publish_eligibility(comp)
    comp["voting_duration_days"] = v_eval["voting_duration_days"]
    comp["voting_time"] = v_eval["voting_duration_days"]
    comp["voting_starts_at"] = v_eval["voting_starts_at"]
    comp["voting_ends_at"] = v_eval["voting_ends_at"]
    comp["voting_remaining_seconds"] = v_eval["voting_remaining_seconds"]
    comp["can_vote"] = v_eval["can_vote"]
    comp["voting_status"] = v_eval["effective_voting_status"]
    comp["can_publish_submissions"] = p_eval["can_publish"]

    # Enrich with explicit submission field configuration
    comp = enrich_competition_submission_config(comp)
    from app.services.competition_round_service import is_public_leaderboard_enabled
    comp["score_visible_for_public"] = is_public_leaderboard_enabled(comp)
    ShareService.enrich_competition(comp)
    return comp


@router.get("/v1/competitions/{comp_id}/share", response_model=ShareLinkResponse)
async def get_competition_v1_share_links(comp_id: str):
    """
    Public/User endpoint: returns shareable deep-link, direct registration link,
    pre-composed share text, and social share links (WhatsApp, Facebook, Twitter, LinkedIn, Telegram).
    """
    c_id = safe_object_id(comp_id)
    comp = None
    if c_id:
        comp = await competition_collection.find_one({"_id": c_id})
    if not comp:
        comp = await competition_collection.find_one({"_id": comp_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")
    return ShareService.build_competition_share_data(comp)


@router.get("/v1/competitions/{comp_id}/registration-status")
async def get_competition_registration_status(comp_id: str):
    """
    Public/User endpoint: Returns authoritative real-time registration status,
    open/close window dates, capacity limits, and whether registration is allowed right now.
    """
    c_id = safe_object_id(comp_id)
    if not c_id:
        raise HTTPException(status_code=400, detail="Invalid competition ID format.")
    comp = await competition_collection.find_one({"_id": c_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    status_info = evaluate_competition_registration_status(comp)
    return {
        "competition_id": str(comp["_id"]),
        "title": comp.get("title"),
        **status_info,
    }

@router.get("/v1/competitions/{comp_id}/eligibility")
@router.get("/v1/competitions/{comp_id}/categories/{category_name}/eligibility")
async def check_eligibility(
    comp_id: str,
    category: Optional[str] = Query(None),
    category_name: Optional[str] = None,
    date_of_birth: Optional[str] = Query(None),
    user: dict = Depends(get_current_user_allow_incomplete)
):
    """Checks user eligibility based on age, supporting specific category requirements and date of birth calculation."""
    c_id = safe_object_id(comp_id)
    if not c_id:
        raise HTTPException(status_code=400, detail="Invalid competition ID format.")

    comp = await competition_collection.find_one({"_id": c_id, "is_published": True})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    # First check if competition registration is currently open
    reg_lifecycle = evaluate_competition_registration_status(comp)
    if not reg_lifecycle["can_register"]:
        return {
            "eligible": False,
            "status": "REGISTRATION_CLOSED",
            "reason": reg_lifecycle["reason"],
            "registration_status": reg_lifecycle["registration_status"],
            "can_register": False,
        }

    target_cat_query = category_name or category
    comp_categories = comp.get("categories") or []
    target_category = None

    if target_cat_query and target_cat_query.strip():
        c_clean = target_cat_query.strip()
        target_category = next(
            (c for c in comp_categories if isinstance(c, dict) and c.get("name", "").strip().lower() == c_clean.lower()),
            None
        )
        if not target_category and comp_categories:
            valid_names = [c.get("name") for c in comp_categories if isinstance(c, dict) and c.get("name")]
            return {
                "eligible": False,
                "status": "INVALID_CATEGORY",
                "reason": f"Category '{c_clean}' does not exist for this competition. Available categories: {', '.join(valid_names)}",
                "registration_status": reg_lifecycle["registration_status"],
                "can_register": False,
                "available_categories": valid_names,
            }
    elif len(comp_categories) == 1:
        target_category = comp_categories[0]

    min_age = None
    max_age = None
    age_limit_str = None

    if target_category:
        c_name = str(target_category.get("name") or "").strip()
        min_age = target_category.get("min_age")
        max_age = target_category.get("max_age")
        age_limit_str = target_category.get("age_limit")
        desc = target_category.get("description")

        is_open = False
        if isinstance(age_limit_str, str) and any(w in age_limit_str.lower() for w in ["open", "all ages", "any", "no limit"]):
            is_open = True
        if c_name.lower() == "group" and min_age == 8 and max_age == 14:
            if not desc or not any(w in str(desc).lower() for w in ["year", "yr", "age"]):
                is_open = True

        if is_open or (min_age is None and max_age is None):
            min_age = None
            max_age = None
            age_limit_str = "Open for all ages"
        else:
            if (min_age is None or max_age is None) and age_limit_str:
                p_min, p_max = parse_age_limit(age_limit_str)
                if min_age is None:
                    min_age = p_min
                if max_age is None:
                    max_age = p_max
            if not age_limit_str:
                if min_age is not None and max_age is not None:
                    age_limit_str = f"{min_age}-{max_age} years"
                elif min_age is not None:
                    age_limit_str = f"{min_age}+ years"
                elif max_age is not None:
                    age_limit_str = f"Up to {max_age} years"
                else:
                    age_limit_str = "Open for all ages"
    else:
        min_age = comp.get("min_age")
        max_age = comp.get("max_age")
        age_limit_str = comp.get("age_limit")
        is_open = False
        if isinstance(age_limit_str, str) and any(w in age_limit_str.lower() for w in ["open", "all ages", "any", "no limit"]):
            is_open = True
        if is_open or (min_age is None and max_age is None):
            min_age = None
            max_age = None
            age_limit_str = "Open for all ages"
        else:
            if (min_age is None or max_age is None) and age_limit_str:
                p_min, p_max = parse_age_limit(age_limit_str)
                if min_age is None:
                    min_age = p_min
                if max_age is None:
                    max_age = p_max
            if not age_limit_str:
                if min_age is not None and max_age is not None:
                    age_limit_str = f"{min_age}-{max_age} years"
                elif min_age is not None:
                    age_limit_str = f"{min_age}+ years"
                elif max_age is not None:
                    age_limit_str = f"Up to {max_age} years"
                else:
                    age_limit_str = "Open for all ages"

    cat_display_name = target_category.get("name") if target_category else comp.get("category", "General")

    if min_age is None and max_age is None:
        return {
            "eligible": True,
            "status": "ELIGIBLE",
            "reason": f"Category '{cat_display_name}' is open for all ages.",
            "category": cat_display_name,
            "age_limit": "Open for all ages",
            "registration_status": reg_lifecycle["registration_status"],
            "can_register": True,
        }

    raw_dob = date_of_birth or user.get("date_of_birth") or user.get("dob")
    age = calculate_age(raw_dob)
    if age < 0 and user.get("age") is not None:
        try:
            age = int(user["age"])
        except (ValueError, TypeError):
            pass

    dob_display = str(raw_dob)[:10] if raw_dob else None

    if age < 0:
        return {
            "eligible": False,
            "status": "PROFILE_INCOMPLETE",
            "reason": f"Date of birth or age is required in your profile for eligibility verification for category '{cat_display_name}'.",
            "category": cat_display_name,
            "age_limit": age_limit_str,
            "registration_status": reg_lifecycle["registration_status"],
            "can_register": True,
        }

    cat_name_str = f" for category '{cat_display_name}'" if cat_display_name else ""
    if min_age is not None and age < min_age:
        return {
            "eligible": False,
            "status": "NOT_ELIGIBLE",
            "reason": f"Minimum age requirement{cat_name_str} is {min_age}. This category requires age {age_limit_str}, but your calculated age is {age} years (Date of birth: {dob_display}).",
            "category": cat_display_name,
            "calculated_age": age,
            "date_of_birth": dob_display,
            "min_age": min_age,
            "max_age": max_age,
            "age_limit": age_limit_str,
            "registration_status": reg_lifecycle["registration_status"],
            "can_register": False,
        }
    if max_age is not None and age > max_age:
        return {
            "eligible": False,
            "status": "NOT_ELIGIBLE",
            "reason": f"Maximum age requirement{cat_name_str} is {max_age}. This category requires age {age_limit_str}, but your calculated age is {age} years (Date of birth: {dob_display}).",
            "category": cat_display_name,
            "calculated_age": age,
            "date_of_birth": dob_display,
            "min_age": min_age,
            "max_age": max_age,
            "age_limit": age_limit_str,
            "registration_status": reg_lifecycle["registration_status"],
            "can_register": False,
        }

    eligible_categories = []
    for cat in comp_categories:
        if not isinstance(cat, dict):
            continue
        c_name = str(cat.get("name") or "").strip()
        c_min = cat.get("min_age")
        c_max = cat.get("max_age")
        c_lim = cat.get("age_limit")
        c_desc = cat.get("description")
        is_open = False
        if isinstance(c_lim, str) and any(w in c_lim.lower() for w in ["open", "all ages", "any", "no limit"]):
            is_open = True
        if c_name.lower() == "group" and c_min == 8 and c_max == 14:
            if not c_desc or not any(w in str(c_desc).lower() for w in ["year", "yr", "age"]):
                is_open = True
        if is_open or (c_min is None and c_max is None):
            eligible_categories.append(cat.get("name"))
            continue
        if (c_min is None or c_max is None) and c_lim:
            p_min, p_max = parse_age_limit(c_lim)
            if c_min is None:
                c_min = p_min
            if c_max is None:
                c_max = p_max
        if (c_min is None or age >= c_min) and (c_max is None or age <= c_max):
            eligible_categories.append(cat.get("name"))

    return {
        "eligible": True,
        "status": "ELIGIBLE",
        "reason": "User is eligible.",
        "category": cat_display_name,
        "calculated_age": age,
        "date_of_birth": dob_display,
        "age_limit": age_limit_str,
        "eligible_categories": eligible_categories,
        "categories": [c.get("name") for c in comp_categories if isinstance(c, dict) and c.get("name")],
        "registration_status": reg_lifecycle["registration_status"],
        "can_register": True,
    }

@router.get("/v1/competitions/{comp_id}/my-registration")
async def get_my_competition_registration_status(
    comp_id: str,
    round_number: Optional[int] = Query(None, ge=1, description="Optional round number to inspect submission status for."),
    user: dict = Depends(get_current_user)
):
    """
    Authoritative check for the current user's registration status in a competition.
    Returns whether the user has registered, payment status, round qualification,
    and submission state strictly scoped to the requested/active round.
    """
    user_email = user.get("email")
    if not user_email:
        return {"is_registered": False, "is_confirmed": False, "status": "NOT_REGISTERED"}

    c_variants: List[Any] = [str(comp_id)]
    if ObjectId.is_valid(str(comp_id)):
        c_variants.append(ObjectId(str(comp_id)))

    comp = await competition_collection.find_one({"_id": ObjectId(str(comp_id))}) if ObjectId.is_valid(str(comp_id)) else None
    if not comp:
        comp = await competition_collection.find_one({"$or": [{"_id": str(comp_id)}, {"id": str(comp_id)}]})

    from app.services.competition_round_service import CompetitionRoundService
    rounds = CompetitionRoundService.normalize_competition_rounds(comp or {})
    curr_round = int((comp or {}).get("current_round") or 1)
    target_round = int(round_number or curr_round)

    # 1. Check advanced competition registration (case-insensitive email)
    existing = await competition_registration_collection.find_one({
        "competition_id": {"$in": c_variants},
        "$or": [{"user_email": ci_email_eq(user_email)}, {"email": ci_email_eq(user_email)}],
    })

    # 2. Check legacy registration collection fallback
    if not existing:
        existing = await registration_collection.find_one({
            "activity_id": {"$in": c_variants},
            "email": ci_email_eq(user_email),
            "activity_type": "competition"
        })

    if not existing:
        return {
            "is_registered": False,
            "is_confirmed": False,
            "status": "NOT_REGISTERED",
            "current_round": curr_round,
            "round_number": target_round,
            "total_rounds": len(rounds),
            "rounds": rounds,
        }

    is_confirmed = (
        existing.get("status") == RegistrationStatus.CONFIRMED.value
        or existing.get("payment_status") in (PaymentStatus.PAID.value, PaymentStatus.NOT_REQUIRED.value)
        or existing.get("is_confirmed") is True
    )

    is_qualified_for_round = CompetitionRoundService.is_registration_qualified_for_round(existing, target_round)
    qualified_rounds = sorted({
        int(x) for x in (existing.get("qualified_rounds") or [1]) if str(x).isdigit()
    })
    if not qualified_rounds:
        qualified_rounds = [1]
    round_status = str(existing.get("round_status") or ("QUALIFIED" if is_qualified_for_round else "ELIMINATED")).upper()
    active_round_cfg = next((r for r in rounds if r["round_number"] == target_round), None)

    # Pick authoritative submission STRICTLY for target_round (Round 1 photos do NOT count as Round 2 submissions)
    matching_subs = await competition_submission_collection.find({
        "$and": [
            {"competition_id": {"$in": c_variants}},
            {"user_email": ci_email_eq(user_email)},
            CompetitionRoundService.build_round_filter(target_round),
        ]
    }).to_list(length=20)
    sub = None
    for candidate in matching_subs:
        sub = CompetitionStageService._merge_best_submission(sub, candidate)
    media_meta = CompetitionStageService._extract_submission_media(sub)
    has_media = bool(sub and (media_meta["media_files"] or (isinstance(sub.get("files"), dict) and len(sub["files"]) > 0)))

    return {
        "is_registered": True,
        "is_confirmed": is_confirmed,
        "status": existing.get("status", "PENDING"),
        "payment_status": existing.get("payment_status", "PENDING"),
        "payment_method": existing.get("payment_method", "ONLINE"),
        "category": existing.get("category") or "General",
        "cash_payment": bool(existing.get("cash_payment", False)),
        "cash_status": existing.get("cash_status", ""),
        "registration_reference": existing.get("registration_reference") or existing.get("order_reference"),
        "current_round": curr_round,
        "current_round_name": active_round_cfg.get("name") if active_round_cfg else f"Round {target_round}",
        "round_number": target_round,
        "total_rounds": len(rounds),
        "rounds": rounds,
        "qualified_rounds": qualified_rounds,
        "round_status": round_status,
        "is_qualified_for_current_round": is_qualified_for_round,
        "can_submit": bool(is_confirmed and is_qualified_for_round and not (comp or {}).get("results_published")),
        "has_submitted": has_media,
        "submission_id": str(sub["_id"]) if sub else None,
        "submission_files": media_meta["files"] if sub else {},
        "submission_url": media_meta["submission_url"] if sub else None,
        "audio_url": media_meta["audio_url"] if sub else None,
        "video_url": media_meta.get("video_url") if sub else None,
        "title": sub.get("title") if sub else None,
        "description": sub.get("description") if sub else None,
        "submitted_at": (sub.get("submitted_at") or sub.get("created_at")) if sub else None,
        "updated_at": sub.get("updated_at") if sub else None,
        "registered_at": existing.get("registered_at") or existing.get("created_at")
    }

@router.post("/v1/competitions/{comp_id}/register")
@router.post("/v1/competitions/{comp_id}/participate")
@router.post("/v1/competitions/{comp_id}/categories/{category_name}/participate")
@router.post("/v1/competitions/{comp_id}/categories/{category_name}/register")
async def register_competition(
    comp_id: str,
    category_name: Optional[str] = None,
    rules_accepted: Optional[bool] = Query(None),
    payment_method: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    date_of_birth: Optional[str] = Query(None),
    body: Optional[CompetitionRegisterReq] = Body(None),
    user: dict = Depends(get_current_user_allow_incomplete),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(None, alias="X-Idempotency-Key")
):
    """Registers / participates the user for a competition with age limit, fee safety, cash, and category verification."""
    is_rules_accepted = (
        rules_accepted if rules_accepted is not None
        else (body.rules_accepted if body and body.rules_accepted is not None else False)
    )
    pay_method = (
        payment_method if payment_method is not None
        else (body.payment_method if body and body.payment_method is not None else "ONLINE")
    ).strip().upper()
    if pay_method not in ["ONLINE", "CASH", "OFFLINE"]:
        pay_method = "ONLINE"

    selected_category = (
        category_name if category_name is not None
        else (category if category is not None
        else (body.category if body and body.category is not None else None))
    )
    if selected_category:
        selected_category = selected_category.strip()

    dob_input = (
        date_of_birth if date_of_birth is not None
        else (body.date_of_birth if body and body.date_of_birth is not None
        else (body.dob if body and body.dob is not None else None))
    )

    if not is_rules_accepted:
        raise HTTPException(status_code=400, detail="You must accept the competition rules.")

    c_id = safe_object_id(comp_id)
    if not c_id:
        raise HTTPException(status_code=400, detail="Invalid competition ID format.")

    comp = await competition_collection.find_one({"_id": c_id, "is_published": True})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    # Real-time registration deadline, capacity, and lifecycle enforcement
    assert_registration_allowed(comp)

    # Resolve category selection
    comp_categories = comp.get("categories") or []
    if not selected_category:
        if comp_categories and len(comp_categories) == 1:
            selected_category = comp_categories[0].get("name")
        elif comp.get("category"):
            selected_category = comp.get("category")
        elif comp_categories:
            selected_category = comp_categories[0].get("name")
        else:
            selected_category = "General"
    else:
        if comp_categories:
            cat_match = next(
                (c for c in comp_categories if isinstance(c, dict) and c.get("name", "").strip().lower() == selected_category.lower()),
                None
            )
            if not cat_match:
                valid_names = [c.get("name") for c in comp_categories if isinstance(c, dict) and c.get("name")]
                raise HTTPException(status_code=400, detail=f"Category '{selected_category}' is invalid. Available categories: {', '.join(valid_names)}")
            selected_category = cat_match.get("name")

    user_email = user.get("email")
    if not user_email:
        raise HTTPException(status_code=401, detail="User email not found in session.")

    clean_idem_key = (
        idempotency_key
        or x_idempotency_key
        or f"comp_reg:{comp_id}:{user_email}:{selected_category}"
    )

    # 1. Acquire Idempotency Lock or Replay Cached Result
    idem = await IdempotencyManager.acquire_or_replay(
        key=clean_idem_key,
        payload={"comp_id": comp_id, "category": selected_category, "pay_method": pay_method},
        user_email=user_email,
        endpoint=f"/v1/competitions/{comp_id}/register"
    )
    if idem.is_replay:
        return idem.replay_response()

    # If date_of_birth provided in registration request, verify verified user DOB immutability
    if dob_input:
        assert_dob_modification_allowed(user, dob_input)
        if not user.get("date_of_birth"):
            user["date_of_birth"] = dob_input
            try:
                await user_collection.update_one(
                    {"email": user_email},
                    {"$set": {"date_of_birth": dob_input}}
                )
            except Exception:
                pass

    user_role = str(user.get("role") or "").upper().strip()
    if user_role not in ["JUDGE", "ADMIN", "SUPER_ADMIN", "VOLUNTEER"]:
        is_completed, missing = check_profile_completion(user)
        if not is_completed:
            await IdempotencyManager.fail(clean_idem_key, "Profile incomplete")
            raise HTTPException(
                status_code=403,
                detail=f"Registration incomplete. Please complete your profile details first (Missing: {', '.join(missing)})."
            )

    # Check eligibility for this specific category based on date_of_birth
    eligibility = await check_eligibility(
        comp_id=comp_id,
        category=selected_category,
        date_of_birth=dob_input,
        user=user
    )
    if not eligibility.get("eligible"):
        await IdempotencyManager.fail(clean_idem_key, str(eligibility.get("reason")))
        raise HTTPException(status_code=403, detail=eligibility.get("reason"))

    calc_age = eligibility.get("calculated_age") if eligibility.get("calculated_age") is not None else user.get("age")
    resolved_dob = eligibility.get("date_of_birth") or dob_input or user.get("date_of_birth") or user.get("dob") or ""

    # Check duplicate or pending registration
    existing = await competition_registration_collection.find_one({
        "competition_id": str(comp_id),
        "user_email": user_email
    })
    if not existing:
        legacy = await registration_collection.find_one({
            "activity_id": str(comp_id),
            "email": user_email,
            "activity_type": "competition"
        })
        if legacy:
            existing = legacy

    if existing:
        is_already_confirmed = (
            existing.get("status") == RegistrationStatus.CONFIRMED.value
            or existing.get("payment_status") in (PaymentStatus.PAID.value, PaymentStatus.NOT_REQUIRED.value)
            or existing.get("is_confirmed") is True
        )
        if is_already_confirmed:
            raise HTTPException(status_code=409, detail="Already registered and confirmed for this competition.")

        fee = extract_fee(comp, existing.get("fee", 0.0), category_name=selected_category)
        reg_ref = (
            existing.get("registration_reference")
            or existing.get("order_reference")
            or f"CRG-{uuid.uuid4().hex[:10].upper()}"
        )

        if not existing.get("registration_reference"):
            await competition_registration_collection.update_one(
                {"_id": existing["_id"]},
                {"$set": {"registration_reference": reg_ref}}
            )

        if fee == 0.0:
            await competition_registration_collection.update_one(
                {"_id": existing["_id"]},
                {"$set": {
                    "status": RegistrationStatus.CONFIRMED.value,
                    "payment_status": PaymentStatus.NOT_REQUIRED.value,
                    "payment_status_display": "SUCCESS",
                    "payment_method": pay_method,
                    "category": selected_category,
                    "fee": fee,
                    "price": fee,
                    "entry_fee": fee,
                    "date_of_birth": resolved_dob,
                    "age": calc_age,
                    "eligibility_status": "ELIGIBLE",
                    "registered_at": datetime.now(timezone.utc)
                }}
            )
            try:
                await competition_collection.update_one(
                    {"_id": c_id},
                    {"$inc": {"registered_count": 1}}
                )
            except Exception:
                pass
            return {"message": "Registration confirmed.", "status": RegistrationStatus.CONFIRMED.value, "payment_status": PaymentStatus.NOT_REQUIRED.value, "payment_method": pay_method, "category": selected_category, "reference": reg_ref}

        if pay_method in ["CASH", "OFFLINE"]:
            await competition_registration_collection.update_one(
                {"_id": existing["_id"]},
                {"$set": {
                    "status": RegistrationStatus.CONFIRMED.value,
                    "payment_status": PaymentStatus.PENDING.value,
                    "payment_status_display": "PENDING",
                    "payment_method": "CASH",
                    "category": selected_category,
                    "fee": fee,
                    "price": fee,
                    "entry_fee": fee,
                    "date_of_birth": resolved_dob,
                    "age": calc_age,
                    "eligibility_status": "ELIGIBLE",
                    "cash_payment": True,
                    "cash_status": "PENDING",
                    "registered_at": datetime.now(timezone.utc)
                }}
            )
            try:
                await competition_collection.update_one(
                    {"_id": c_id},
                    {"$inc": {"registered_count": 1}}
                )
            except Exception:
                pass
            return {
                "message": f"Registration updated to Cash on Venue! Cash payment of ₹{fee:.2f} is pending.",
                "status": RegistrationStatus.CONFIRMED.value,
                "payment_status": PaymentStatus.PENDING.value,
                "payment_status_display": "PENDING",
                "payment_method": "CASH",
                "category": selected_category,
                "reference": reg_ref
            }

        # If registration is pending payment, update category & re-initiate payment gateway order
        await competition_registration_collection.update_one(
            {"_id": existing["_id"]},
            {"$set": {
                "category": selected_category,
                "fee": fee,
                "price": fee,
                "entry_fee": fee,
                "date_of_birth": resolved_dob,
                "age": calc_age,
                "eligibility_status": "ELIGIBLE"
            }}
        )
        payment_info = await PaymentService.initiate_payment(
            booking_reference=reg_ref,
            amount=fee,
            currency="INR",
            notes={
                "type": "competition_registration",
                "competition_id": str(comp_id),
                "user_email": user_email,
                "category": selected_category,
                "registration_reference": reg_ref
            }
        )
        return {
            "message": "Registration pending payment. Please proceed to payment.",
            "status": RegistrationStatus.PENDING.value,
            "payment_status": PaymentStatus.PENDING.value,
            "payment_status_display": "PENDING",
            "payment_method": "ONLINE",
            "category": selected_category,
            "payment_info": payment_info,
            "reference": reg_ref
        }

    fee = extract_fee(comp, 0.0, category_name=selected_category)
    reg_ref = f"CRG-{uuid.uuid4().hex[:10].upper()}"

    doc = {
        "registration_reference": reg_ref,
        "competition_id": str(comp_id),
        "user_email": user_email,
        "user_name": user.get("name") or user.get("full_name") or "",
        "user_phone": user.get("phone_number") or user.get("phone") or "",
        "user_id": str(user.get("_id")) if user.get("_id") else "",
        "date_of_birth": resolved_dob,
        "age": calc_age,
        "address": user.get("address") or user.get("full_address") or "",
        "parent_phone_number": user.get("parent_phone_number") or user.get("parent_phone") or user.get("emergency_contact") or "",
        "profile_photo": user.get("profile_photo") or user.get("avatar") or "",
        "govt_id_number": user.get("govt_id_number") or "",
        "govt_id_type": user.get("govt_id_type") or "AADHAAR",
        "is_verified": bool(user.get("is_verified") or user.get("verified_badge")),
        "verified_badge": bool(user.get("is_verified") or user.get("verified_badge")),
        "category": selected_category,
        "eligibility_status": "ELIGIBLE",
        "rules_accepted": is_rules_accepted,
        "fee": fee,
        "price": fee,
        "entry_fee": fee,
        "payment_method": pay_method,
        "registered_at": datetime.now(timezone.utc)
    }

    if fee == 0.0:
        # Atomic participant capacity check
        max_p = comp.get("max_participants") or comp.get("capacity")
        if max_p is not None and int(max_p) > 0:
            c_res = await competition_collection.update_one(
                {
                    "_id": c_id,
                    "$expr": {"$lt": [{"$ifNull": ["$registered_count", 0]}, int(max_p)]}
                },
                {"$inc": {"registered_count": 1}}
            )
            if c_res.modified_count == 0:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Registration closed: participant capacity limit ({max_p}) has been reached."
                )
        else:
            try:
                await competition_collection.update_one({"_id": c_id}, {"$inc": {"registered_count": 1}})
            except Exception:
                pass

        doc["status"] = RegistrationStatus.CONFIRMED.value
        doc["payment_status"] = PaymentStatus.NOT_REQUIRED.value
        doc["payment_status_display"] = "SUCCESS"
        await competition_registration_collection.insert_one(doc)
        return {"message": "Registration confirmed.", "status": RegistrationStatus.CONFIRMED.value, "payment_status": PaymentStatus.NOT_REQUIRED.value, "payment_method": pay_method, "category": selected_category, "reference": reg_ref}
    elif pay_method in ["CASH", "OFFLINE"]:
        # Atomic participant capacity check
        max_p = comp.get("max_participants") or comp.get("capacity")
        if max_p is not None and int(max_p) > 0:
            c_res = await competition_collection.update_one(
                {
                    "_id": c_id,
                    "$expr": {"$lt": [{"$ifNull": ["$registered_count", 0]}, int(max_p)]}
                },
                {"$inc": {"registered_count": 1}}
            )
            if c_res.modified_count == 0:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Registration closed: participant capacity limit ({max_p}) has been reached."
                )
        else:
            try:
                await competition_collection.update_one({"_id": c_id}, {"$inc": {"registered_count": 1}})
            except Exception:
                pass

        doc["status"] = RegistrationStatus.CONFIRMED.value
        doc["payment_status"] = PaymentStatus.PENDING.value
        doc["payment_status_display"] = "PENDING"
        doc["payment_method"] = "CASH"
        doc["cash_payment"] = True
        doc["cash_status"] = "PENDING"
        await competition_registration_collection.insert_one(doc)
        return {
            "message": f"Registration confirmed! Cash payment of ₹{fee:.2f} is pending at the venue.",
            "status": RegistrationStatus.CONFIRMED.value,
            "payment_status": PaymentStatus.PENDING.value,
            "payment_status_display": "PENDING",
            "payment_method": "CASH",
            "category": selected_category,
            "reference": reg_ref
        }
    else:
        doc["status"] = RegistrationStatus.PENDING.value
        doc["payment_status"] = PaymentStatus.PENDING.value
        doc["payment_status_display"] = "PENDING"
        doc["payment_method"] = "ONLINE"
        await competition_registration_collection.insert_one(doc)
        payment_info = await PaymentService.initiate_payment(
            booking_reference=reg_ref,
            amount=fee,
            currency="INR",
            notes={
                "type": "competition_registration",
                "competition_id": str(comp_id),
                "user_email": user_email,
                "category": selected_category,
                "registration_reference": reg_ref
            }
        )
        return {
            "message": "Registration pending payment.",
            "status": RegistrationStatus.PENDING.value,
            "payment_status": PaymentStatus.PENDING.value,
            "payment_status_display": "PENDING",
            "payment_method": "ONLINE",
            "category": selected_category,
            "payment_info": payment_info,
            "reference": reg_ref
        }

@router.post(
    "/v1/competitions/{comp_id}/submissions",
    summary="Submit Competition Entry Files / Links",
    response_description="Returns the processed submission document with verified file URLs and links",
)
async def submit_files(
    comp_id: str,
    files: list[UploadFile] = File(..., description="Multipart files or text files containing YouTube links"),
    field_names: str = Form(..., description="JSON-encoded array of strings or comma-separated list of field names matching dynamic fields"),
    title: Optional[str] = Form(None, description="Optional title/name of the submitted entry or artwork"),
    description: Optional[str] = Form(None, description="Optional description or caption for the submission"),
    round_number: Optional[int] = Form(None, description="Optional target round number (defaults to active competition round)"),
    user: dict = Depends(get_current_user),
):
    """
    Submit competition entry files and/or performance links.

    ### Submission Rules & Policies:
    - **Audio Fields (`Audio`, `Audio Only`):**
      - Strictly **MP3 format (`.mp3`)** only.
      - Binary header magic bytes are strictly verified (ID3v2 or MPEG Sync).
      - Rejects WAV, MP4/M4A, AAC, and all non-MP3 containers.
      - Uploaded to Cloudinary (`eventora/submissions`) and secure Cloudinary URL is stored.
    - **Video Fields (`Video`, `Performance Video`):**
      - Strictly **YouTube links** only (`https://youtube.com/watch?v=...`, `https://youtu.be/...`, or `https://youtube.com/shorts/...`).
      - Direct video file uploads (`.mp4`, `.mov`, `.avi`, `.mkv`) are strictly rejected with HTTP 400.
      - YouTube link is stored directly in database (no Cloudinary consumption).
    - **Dual Fields (`Video/Audio`, `Audio/Video`):**
      - Accepts either an MP3 audio file (uploaded to Cloudinary) or a YouTube video link (saved directly).
    - **Field Names Format:**
      - JSON string (e.g., `["Performance Entry (Video/Audio or Link)"]`) or comma-separated string.
      - Automatically normalizes legacy `Video, Audio` to `Video/Audio`.
    """
    c_id = safe_object_id(comp_id)
    if not c_id:
        raise HTTPException(status_code=400, detail="Invalid competition ID format.")

    comp = await competition_collection.find_one({"_id": c_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    if comp.get("results_published"):
        raise HTTPException(
            status_code=403,
            detail="Official results have already been published. Entries can no longer be edited."
        )

    user_email = user.get("email")
    if not user_email:
        raise HTTPException(status_code=401, detail="User email not found in session.")

    # Verify confirmed registration (supports online paid, free, and confirmed cash-on-spot; case-insensitive email)
    reg_comp_variants: List[Any] = [str(comp_id)]
    if ObjectId.is_valid(str(comp_id)):
        reg_comp_variants.append(ObjectId(str(comp_id)))
    reg = await competition_registration_collection.find_one({
        "competition_id": {"$in": reg_comp_variants},
        "$and": [
            {"$or": [{"user_email": ci_email_eq(user_email)}, {"email": ci_email_eq(user_email)}]},
            {"$or": [
                {"status": RegistrationStatus.CONFIRMED.value},
                {"is_confirmed": True},
                {"payment_status": {"$in": [PaymentStatus.PAID.value, PaymentStatus.NOT_REQUIRED.value]}},
            ]},
        ],
    })
    if not reg:
        legacy_reg = await registration_collection.find_one({
            "activity_id": {"$in": reg_comp_variants},
            "email": ci_email_eq(user_email),
            "status": "CONFIRMED",
        })
        if not legacy_reg:
            raise HTTPException(status_code=403, detail="Confirmed registration required to submit.")
        reg = legacy_reg

    from app.services.competition_round_service import CompetitionRoundService
    target_round = int(round_number or comp.get("current_round") or 1)
    if target_round > 1 and not CompetitionRoundService.is_registration_qualified_for_round(reg, target_round):
        raise HTTPException(
            status_code=403,
            detail=f"Only contestants qualified for Round {target_round} can submit an entry for this round."
        )

    # Dynamic Fields and Competition Submission Settings Check
    comp = enrich_competition_submission_config(comp)
    sub_cfg = comp.get("submission_format_config") or {}
    allow_file = bool(comp.get("allow_file_upload", sub_cfg.get("allow_file_upload", True)))
    allow_video = bool(comp.get("allow_video_link", sub_cfg.get("allow_video_link", False)))
    allow_video_upload = bool(comp.get("allow_video_upload", sub_cfg.get("allow_video_upload", False)))
    allow_audio = bool(comp.get("allow_audio_upload", sub_cfg.get("allow_audio_upload", False)))
    require_all = bool(sub_cfg.get("require_all_fields", False))

    fields = comp.get("dynamic_submission_fields", [])
    valid_field_names = [f["name"] for f in fields if isinstance(f, dict) and f.get("name")]
    expected_fields = [f["name"] for f in fields if isinstance(f, dict) and f.get("required") and f.get("name")]

    # Parse field_names (support both JSON array and comma-separated string)
    raw_fn = field_names.strip()
    if raw_fn.startswith("[") and raw_fn.endswith("]"):
        try:
            provided_fields = [str(x).strip() for x in json.loads(raw_fn)]
        except Exception:
            provided_fields = [f.strip() for f in raw_fn.split(",") if f.strip()]
    else:
        provided_fields = [f.strip() for f in raw_fn.split(",") if f.strip()]

    # Normalize legacy field naming variations if needed
    normalized_expected = [
        ef.replace("Video, Audio", "Video/Audio").replace("video,audio", "video/audio")
        for ef in expected_fields
    ]
    normalized_provided = [
        pf.replace("Video, Audio", "Video/Audio").replace("video,audio", "video/audio")
        for pf in provided_fields
    ]
    norm_valid_fields = [
        vf.replace("Video, Audio", "Video/Audio").replace("video,audio", "video/audio")
        for vf in valid_field_names
    ]

    # Graceful alias resolution when competition uses standard single submission field
    if len(norm_valid_fields) == 1 and len(normalized_provided) == 1:
        single_valid = norm_valid_fields[0]
        prov_lower = normalized_provided[0].lower()
        if single_valid in ("file_submission", "artwork_image") and prov_lower in (
            "file", "file_submission", "image", "artwork", "artwork_image", "art", "picture", "photo",
            "video", "video_file", "video_upload",
        ):
            normalized_provided[0] = single_valid
            provided_fields[0] = valid_field_names[0]
        elif single_valid in ("video_link", "video_file") and prov_lower in (
            "video", "video_link", "video_file", "video_upload", "video_submission", "file", "file_submission",
        ):
            normalized_provided[0] = single_valid
            provided_fields[0] = valid_field_names[0]

    # Validate that every provided field matches an enabled competition field
    if norm_valid_fields:
        for pf, norm_pf in zip(provided_fields, normalized_provided):
            match_found = (
                pf in valid_field_names
                or norm_pf in norm_valid_fields
                or pf.lower() in [x.lower() for x in valid_field_names]
                or norm_pf.lower() in [x.lower() for x in norm_valid_fields]
            )
            if not match_found:
                raise HTTPException(
                    status_code=400,
                    detail=f"Field '{pf}' is not enabled for this competition. Allowed fields: {valid_field_names}"
                )

    # Required field verification
    if require_all:
        missing = set(normalized_expected) - set(normalized_provided)
        if missing:
            raise HTTPException(status_code=400, detail=f"Missing required fields: {list(missing)}")
    else:
        # At least one of the enabled fields must be provided if expected fields exist
        if normalized_expected and not set(normalized_provided).intersection(set(normalized_expected)):
            raise HTTPException(status_code=400, detail=f"At least one valid submission field is required from: {expected_fields}")

    if len(files) != len(provided_fields):
        raise HTTPException(status_code=400, detail="Number of files does not match number of field names provided.")

    # Process files: enforce strict validation against enabled competition submission formats
    uploaded_urls = {}
    for i, file_obj in enumerate(files):
        field_name = provided_fields[i]
        norm_field_name = normalized_provided[i]

        field_cfg = next(
            (f for f in fields if isinstance(f, dict) and f.get("name") in (field_name, norm_field_name)),
            {}
        )
        field_type = (field_cfg.get("type") or "").upper()
        field_name_lower = norm_field_name.lower()

        is_url_only_field = field_type == "URL"
        is_video_field = field_type == "VIDEO" or "video" in field_name_lower
        is_audio_field = field_type == "AUDIO" or "audio" in field_name_lower
        is_image_field = field_type == "IMAGE"
        is_dual_field = is_video_field and is_audio_field

        # 1. Check if submission is a web link (YouTube video link)
        link_url = await AudioValidator.validate_and_extract_link(file_obj, field_name)
        if link_url:
            if not (allow_video or allow_video_upload):
                raise HTTPException(
                    status_code=400,
                    detail=f"Video link submissions are not allowed for this competition."
                )
            is_yt = AudioValidator.is_valid_youtube_url(link_url)
            if is_yt:
                # Valid YouTube link: stored directly in database!
                uploaded_urls[norm_field_name] = link_url
                continue

            # Link was provided, but is not a valid YouTube link
            if is_video_field or is_dual_field or is_url_only_field:
                raise HTTPException(
                    status_code=400,
                    detail=f"For video entries in '{field_name}', only valid YouTube links (e.g. https://www.youtube.com/watch?v=... or https://youtu.be/...) are accepted."
                )
            elif is_audio_field:
                raise HTTPException(
                    status_code=400,
                    detail=f"Audio field '{field_name}' requires an audio/music file upload, not a link."
                )
            else:
                uploaded_urls[norm_field_name] = link_url
                continue

        # 2. It is a binary file upload.
        filename_lower = (file_obj.filename or "").lower()
        file_ext = os.path.splitext(filename_lower)[1]
        ct = (file_obj.content_type or "").split(";")[0].strip().lower()

        is_video_candidate = (
            file_ext in VIDEO_EXTENSIONS
            or ct.startswith("video/")
        )
        # Treat video-typed fields and video/* uploads (including .webm/.3gp/.3gpp videos) as video,
        # NOT audio, unless the target field is explicitly an AUDIO field.
        is_video_priority = (
            (is_video_field and not is_dual_field)
            or (ct.startswith("video/") and not is_audio_field)
            or (
                file_ext in {".webm", ".3gp", ".3gpp"}
                and not is_audio_field
                and not ct.startswith("audio/")
                and (is_video_field or allow_video_upload or allow_video or allow_file)
            )
        )
        is_audio_candidate = (
            not is_video_priority
            and (
                file_ext in ALLOWED_AUDIO_EXTENSIONS
                or ct.startswith("audio/")
                or ct == "application/ogg"
                or (is_audio_field and not is_video_field)
            )
        )
        is_convertible_video_for_audio = is_audio_field and not is_video_field and is_video_candidate
        is_direct_video_upload = (
            not is_convertible_video_for_audio
            and (
                is_video_priority
                or file_ext in STRICT_VIDEO_EXTENSIONS
                or (file_ext in VIDEO_EXTENSIONS and not is_audio_candidate)
                or (ct.startswith("video/") and not is_audio_candidate and not ct.startswith("video/ogg"))
                or (is_video_field and not is_audio_candidate)
            )
        )

        # Reject binary files in URL-only fields and compressed SVGZ scripts
        if is_url_only_field:
            raise HTTPException(
                status_code=400,
                detail=f"Field '{field_name}' only accepts a valid YouTube URL link, not a binary file upload."
            )
        if file_ext in WEB_UNSAFE_IMAGE_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Compressed SVGZ images are blocked for security reasons on '{field_name}'."
            )
        if is_image_field or (file_ext in ALLOWED_IMAGE_EXTENSIONS and not is_audio_field and not is_video_field):
            max_img_mb = min(float(field_cfg.get("max_size_mb") or MAX_IMAGE_UPLOAD_MB), MAX_VIDEO_UPLOAD_MB)
            await AudioValidator.validate_image_file(file_obj, field_name, max_size_mb=max_img_mb)
            upload_max_mb = max_img_mb
            is_image_field = True
            is_direct_video_upload = False
            is_audio_candidate = False
        # 3. Direct video upload verification (.mp4, .mov, .avi, .mkv, .wmv, .flv, .rmvb, etc.)
        elif is_direct_video_upload:
            if not (allow_video_upload or allow_video or allow_file):
                raise HTTPException(
                    status_code=400,
                    detail=f"Video file uploads are not allowed for this competition."
                )
            upload_max_mb = min(float(field_cfg.get("max_size_mb") or MAX_VIDEO_UPLOAD_MB), MAX_VIDEO_UPLOAD_MB)
            await AudioValidator.validate_video_file(file_obj, field_name, max_size_mb=upload_max_mb)
        # 4. Audio upload verification (also accepts video/MPEG files on AUDIO fields and converts to MP3)
        elif is_audio_field or is_convertible_video_for_audio or (is_audio_candidate and not allow_file):
            if not allow_audio:
                raise HTTPException(
                    status_code=400,
                    detail=f"Audio uploads are not allowed for this competition."
                )
            await AudioValidator.validate_audio_file(file_obj, field_name, allow_video_to_audio=True)
            upload_max_mb = min(float(field_cfg.get("max_size_mb") or MAX_VIDEO_UPLOAD_MB), MAX_VIDEO_UPLOAD_MB)
        else:
            # 5. General / Image file upload verification
            if not allow_file:
                raise HTTPException(
                    status_code=400,
                    detail=f"File uploads are not allowed for this competition."
                )
            upload_max_mb = min(float(field_cfg.get("max_size_mb") or MAX_VIDEO_UPLOAD_MB), MAX_VIDEO_UPLOAD_MB)

        # 6. Stream to disk-backed temp file in 1 MB chunks (low-RAM) & upload to Cloudinary
        temp_stream = await _spool_upload_to_temp_file(file_obj, field_name, max_size_mb=upload_max_mb)
        try:
            if (is_audio_field and not is_direct_video_upload) or (is_audio_candidate and not is_direct_video_upload):
                cloud_url = await asyncio.to_thread(
                    upload_audio,
                    temp_stream,
                    folder="eventora/submissions",
                    filename=file_obj.filename,
                )
            elif is_direct_video_upload:
                cloud_url = await asyncio.to_thread(
                    upload_video,
                    temp_stream,
                    folder="eventora/submissions/videos",
                    filename=file_obj.filename,
                )
            else:
                cloud_url = await asyncio.to_thread(
                    upload_image,
                    temp_stream,
                    folder="eventora/submissions",
                    filename=file_obj.filename,
                )
        finally:
            try:
                temp_stream.close()
            except Exception:
                pass
        if not cloud_url:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to upload submission file for '{field_name}' to cloud storage. Please try again."
            )

        uploaded_urls[norm_field_name] = cloud_url

    # Check existing submission STRICTLY for target_round (never overwrite Round 1 photo when uploading Round 2!)
    c_variants: List[Any] = [str(comp_id)]
    if ObjectId.is_valid(str(comp_id)):
        c_variants.append(ObjectId(str(comp_id)))
    existing_candidates = await competition_submission_collection.find({
        "$and": [
            {"competition_id": {"$in": c_variants}},
            {"user_email": {"$regex": f"^{re.escape(user_email)}$", "$options": "i"}},
            CompetitionRoundService.build_round_filter(target_round),
        ]
    }).to_list(length=20)
    existing_sub = None
    for candidate in existing_candidates:
        existing_sub = CompetitionStageService._merge_best_submission(existing_sub, candidate)

    now_utc = datetime.now(timezone.utc)
    sub_category = reg.get("category") or comp.get("category") or "General"
    sub_dob = reg.get("date_of_birth") or user.get("date_of_birth") or user.get("dob")
    sub_age = reg.get("age") or user.get("age")
    if existing_sub:
        prev_files = existing_sub.get("files") if isinstance(existing_sub.get("files"), dict) else {}
        merged_files = {**prev_files, **uploaded_urls}
        is_edit = bool(prev_files)
    else:
        merged_files = dict(uploaded_urls)
        is_edit = False

    media_meta = CompetitionStageService._extract_submission_media({"files": merged_files})
    primary_sub_url = media_meta["submission_url"] or next(iter(merged_files.values()), None)
    primary_audio_url = media_meta["audio_url"]
    primary_video_url = media_meta.get("video_url")
    p_name = str(reg.get("user_name") or user.get("full_name") or user.get("name") or user_email.split("@")[0].title())
    media_urls = [str(u) for u in merged_files.values() if isinstance(u, str) and u.strip()]
    primary_media_url = primary_sub_url or (media_urls[0] if media_urls else "")
    clean_title = title.strip() if title and title.strip() else (existing_sub.get("title") if existing_sub else None)
    clean_desc = description.strip() if description and description.strip() else (existing_sub.get("description") if existing_sub else None)

    # New submissions stay unpublished for voting until admin publishes, unless competition gallery is already published
    default_pub_for_voting = bool(comp.get("submissions_published", False))

    if existing_sub:
        update_sub_fields = {
            "competition_id": str(comp_id),
            "user_email": user_email,
            "user_id": str(user.get("_id") or ""),
            "user_name": p_name,
            "registration_id": str(reg.get("_id") or ""),
            "registration_reference": reg.get("registration_reference") or f"CRG-{str(reg.get('_id', ''))[:8]}",
            "files": merged_files,
            "audio_url": primary_audio_url,
            "video_url": primary_video_url,
            "submission_url": primary_sub_url,
            "media_url": primary_sub_url,
            "image_urls": media_urls,
            "primary_image_url": primary_media_url,
            "artwork_url": primary_media_url,
            "image_url": primary_media_url,
            "category": sub_category,
            "round_number": target_round,
            "date_of_birth": sub_dob,
            "age": sub_age,
            "status": existing_sub.get("status") if existing_sub.get("status") in ("APPROVED", "Scored") else SubmissionStatus.SUBMITTED.value,
            "updated_at": now_utc,
        }
        if clean_title is not None:
            update_sub_fields["title"] = clean_title
        if clean_desc is not None:
            update_sub_fields["description"] = clean_desc
        if "is_published_for_voting" not in existing_sub:
            update_sub_fields["is_published_for_voting"] = default_pub_for_voting

        await competition_submission_collection.update_one(
            {"_id": existing_sub["_id"]},
            {"$set": update_sub_fields}
        )
        sub_id = str(existing_sub["_id"])
    else:
        doc = {
            "competition_id": str(comp_id),
            "user_email": user_email,
            "user_id": str(user.get("_id") or ""),
            "user_name": p_name,
            "registration_id": str(reg.get("_id") or ""),
            "registration_reference": reg.get("registration_reference") or f"CRG-{str(reg.get('_id', ''))[:8]}",
            "category": sub_category,
            "round_number": target_round,
            "date_of_birth": sub_dob,
            "age": sub_age,
            "title": clean_title,
            "description": clean_desc,
            "files": merged_files,
            "audio_url": primary_audio_url,
            "video_url": primary_video_url,
            "submission_url": primary_sub_url,
            "media_url": primary_sub_url,
            "image_urls": media_urls,
            "primary_image_url": primary_media_url,
            "artwork_url": primary_media_url,
            "image_url": primary_media_url,
            "is_published_for_voting": default_pub_for_voting,
            "status": SubmissionStatus.SUBMITTED.value,
            "submitted_at": now_utc,
            "updated_at": now_utc,
        }
        res = await competition_submission_collection.insert_one(doc)
        sub_id = str(res.inserted_id)

    # Keep registration & active live stage performer synchronized with updated track/media
    try:
        await competition_registration_collection.update_many(
            {"competition_id": str(comp_id), "user_email": {"$regex": f"^{re.escape(user_email)}$", "$options": "i"}},
            {"$set": {
                "submission_id": sub_id,
                f"round_submissions.{target_round}": sub_id,
                "has_submitted": True,
                "submitted_at": now_utc,
                "submission_url": primary_sub_url,
                "audio_url": primary_audio_url,
                "video_url": primary_video_url,
                "updated_at": now_utc,
            }},
        )
        live_curr = (comp.get("live_stage") or {}).get("current_performer") or {}
        if (live_curr.get("user_email") or "").strip().lower() == user_email.strip().lower():
            await competition_collection.update_one(
                {"_id": c_id},
                {"$set": {
                    "live_stage.current_performer.submission_id": sub_id,
                    "live_stage.current_performer.files": merged_files,
                    "live_stage.current_performer.media_files": media_meta["media_files"],
                    "live_stage.current_performer.submission_url": primary_sub_url,
                    "live_stage.current_performer.audio_url": primary_audio_url,
                    "live_stage.current_performer.video_url": primary_video_url,
                }},
            )
    except Exception:
        pass

    FastCache.delete(f"pub_live_stage_{comp_id}")
    FastCache.delete(f"pub_live_stage_{c_id}")
    FastCache.delete(f"pub_lb_{comp_id}")
    FastCache.delete(f"pub_lb_{c_id}")
    FastCache.delete(f"pub_gallery_{comp_id}")
    FastCache.delete(f"pub_gallery_{c_id}")

    try:
        payload_evt = {
            "event": "submission_updated",
            "type": "SUBMISSION_UPDATED",
            "competition_id": str(comp_id),
            "submission_id": sub_id,
            "user_email": user_email,
            "audio_url": primary_audio_url,
            "video_url": primary_video_url,
            "submission_url": primary_sub_url,
            "timestamp": now_utc.isoformat(),
        }
        await ws_manager.broadcast_to_competition(str(comp_id), payload_evt)
        await ws_manager.broadcast_to_topic("admin:competitions", payload_evt)
        await ws_manager.broadcast_to_topic("admin:events", payload_evt)
    except Exception:
        pass

    pub_flag = existing_sub.get("is_published_for_voting", default_pub_for_voting) if existing_sub else default_pub_for_voting
    return {
        "message": "Submission updated successfully" if is_edit else "Submission successful",
        "is_update": is_edit,
        "submission_id": sub_id,
        "files": merged_files,
        "media_type": media_meta["media_type"],
        "media_files": media_meta["media_files"],
        "audio_url": primary_audio_url,
        "video_url": primary_video_url,
        "youtube_url": media_meta.get("youtube_url"),
        "submission_url": primary_sub_url,
        "image_urls": media_urls,
        "primary_image_url": primary_media_url,
        "artwork_url": primary_media_url,
        "title": clean_title,
        "description": clean_desc,
        "status": update_sub_fields["status"] if existing_sub else SubmissionStatus.SUBMITTED.value,
        "is_published_for_voting": pub_flag,
        "updated_at": now_utc.isoformat(),
        "category": sub_category,
    }


class CompetitionPaymentVerifyReq(BaseModel):
    registration_reference: str
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


@router.post("/v1/competitions/{comp_id}/verify-payment")
async def verify_competition_payment(
    comp_id: str,
    req: CompetitionPaymentVerifyReq,
    user: dict = Depends(get_current_user),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(None, alias="X-Idempotency-Key")
):
    """
    Authoritative, idempotent verification for paid competition registration checkout.
    Executes inside atomic multi-document transaction and synchronizes gateway state.
    """
    c_id = safe_object_id(comp_id)
    if not c_id:
        raise HTTPException(status_code=400, detail="Invalid competition ID format.")

    user_email = user.get("email")
    clean_idem_key = (
        idempotency_key
        or x_idempotency_key
        or f"comp_verify:{req.registration_reference}:{req.razorpay_payment_id}"
    )

    idem = await IdempotencyManager.acquire_or_replay(
        key=clean_idem_key,
        payload=req,
        user_email=user_email,
        endpoint=f"/v1/competitions/{comp_id}/verify-payment"
    )
    if idem.is_replay:
        return idem.replay_response()

    is_valid = PaymentService.verify_payment_signature(
        razorpay_order_id=req.razorpay_order_id,
        razorpay_payment_id=req.razorpay_payment_id,
        razorpay_signature=req.razorpay_signature
    )
    if not is_valid:
        await IdempotencyManager.fail(clean_idem_key, "Invalid payment signature")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Razorpay payment signature. Verification failed."
        )

    reg = await competition_registration_collection.find_one({
        "registration_reference": req.registration_reference
    })
    if not reg or str(reg.get("competition_id")) != str(comp_id):
        await IdempotencyManager.fail(clean_idem_key, "Competition registration not found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Competition registration not found")

    if reg.get("user_email") != user_email and user.get("role") != "super_admin":
        await IdempotencyManager.fail(clean_idem_key, "Unauthorized")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Unauthorized")

    try:
        result = await PaymentReconciliationService.confirm_competition_registration_transactionally(
            reg=reg,
            payment_id=req.razorpay_payment_id,
            order_id=req.razorpay_order_id,
            source="CLIENT_VERIFICATION"
        )
        await IdempotencyManager.complete(clean_idem_key, result, status_code=200)
        return result
    except Exception as e:
        await IdempotencyManager.fail(clean_idem_key, str(e))
        raise
