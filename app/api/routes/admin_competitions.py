from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query, UploadFile, File, Form, Body
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
import asyncio
import re
import json
from bson import ObjectId
from app.core.admin_auth import get_current_admin
from app.core.database import (
    db,
    competition_collection, 
    competition_registration_collection,
    competition_submission_collection,
    submission_review_collection,
    judge_score_collection,
    draft_score_collection,
    judge_feedback_collection,
    coi_skip_collection,
    audience_vote_collection,
    leaderboard_result_collection,
    judging_session_collection,
    competition_stage_collection,
    certificate_collection,
    user_collection,
    registration_collection,
)
from app.schemas.competition import (
    CompetitionCreateReq,
    CompetitionUpdateReq,
    StagePerformerSetReq,
    StageOrderUpdateReq,
    SubmissionStatus,
    parse_age_limit,
)
from app.schemas.attendance import (
    AttendanceStatus,
    AttendanceUpdateReq,
    BulkAttendanceUpdateReq,
    ParticipantAttendanceItem,
    CompetitionAttendanceDashboardResponse,
)
from app.core.websocket import ws_manager
from app.services.cloudinary_srv import (
    upload_image,
    upload_audio,
    delete_cloudinary_asset_by_url,
)
from app.services.audio_validator import AudioValidator
from app.services.competition_lifecycle import dedupe_id_variants


def _invalidate_comp_public_caches(comp_id: str) -> None:
    """Clear short-lived public FastCache entries after admin visibility or publish changes."""
    from app.core.cache import FastCache
    for prefix in (
        f"pub_lb_{comp_id}",
        f"pub_rounds_{comp_id}",
        f"pub_rc_{comp_id}",
        f"act_comp_{comp_id}",
        "act_comps_",
        f"pub_live_stage_{comp_id}",
        f"pub_final_parts_{comp_id}",
        "public_competitions_",
        "public_live_",
    ):
        FastCache.delete(prefix)
from app.services.audit import log_admin_action
from app.services.competition_lifecycle import (
    evaluate_competition_registration_status,
    safe_object_id,
)
from app.services.competition_submission_config import (
    normalize_submission_settings,
    enrich_competition_submission_config,
)
from app.services.competition_stage_service import CompetitionStageService
from app.services.competition_round_service import CompetitionRoundService
from app.schemas.round import RoundsConfigureReq, RoundUpdateReq, AdvanceContestantsReq
from app.services.share_service import ShareService
from datetime import datetime, timezone

def normalize_competition_categories(comp_dict: dict, default_fee: Optional[float] = None) -> dict:
    """
    Ensures categories list is populated, normalized with age_limit strings and category-specific pricing,
    and backwards compatible with category string.
    Supports open-age categories (when min and max age are blank/omitted)
    without forcing hardcoded age constraints.
    """
    raw_categories = comp_dict.get("categories") or []
    if default_fee is not None:
        try:
            comp_default_fee = max(0.0, float(default_fee))
        except (ValueError, TypeError):
            comp_default_fee = 0.0
    else:
        raw_comp_fee = (
            comp_dict.get("participation_fee")
            if comp_dict.get("participation_fee") is not None
            else (comp_dict.get("entry_fee") if comp_dict.get("entry_fee") is not None else (comp_dict.get("fee") if comp_dict.get("fee") is not None else comp_dict.get("price")))
        )
        try:
            comp_default_fee = max(0.0, float(raw_comp_fee)) if raw_comp_fee is not None else 0.0
        except (ValueError, TypeError):
            comp_default_fee = 0.0

    normalized_cats = []

    for cat in raw_categories:
        raw_price = None
        if isinstance(cat, dict):
            c_name = str(cat.get("name") or "").strip()
            min_a = cat.get("min_age")
            max_a = cat.get("max_age")
            age_lim = cat.get("age_limit")
            raw_price = cat.get("price") if cat.get("price") is not None else cat.get("entry_fee")
            if raw_price is None:
                raw_price = cat.get("fee") if cat.get("fee") is not None else cat.get("participation_fee")
            desc = cat.get("description")
            raw_cat_price = cat.get("price") if cat.get("price") is not None else (
                cat.get("entry_fee") if cat.get("entry_fee") is not None else (
                    cat.get("fee") if cat.get("fee") is not None else cat.get("participation_fee")
                )
            )
        elif hasattr(cat, "name"):
            c_name = str(getattr(cat, "name") or "").strip()
            min_a = getattr(cat, "min_age", None)
            max_a = getattr(cat, "max_age", None)
            age_lim = getattr(cat, "age_limit", None)
            raw_price = getattr(cat, "price", None)
            if raw_price is None:
                raw_price = getattr(cat, "entry_fee", None) or getattr(cat, "fee", None) or getattr(cat, "participation_fee", None)
            desc = getattr(cat, "description", None)
            raw_cat_price = getattr(cat, "price", None)
            if raw_cat_price is None:
                raw_cat_price = getattr(cat, "entry_fee", None)
            if raw_cat_price is None:
                raw_cat_price = getattr(cat, "fee", None)
            if raw_cat_price is None:
                raw_cat_price = getattr(cat, "participation_fee", None)
        else:
            continue

        if not c_name:
            continue

        if raw_cat_price is not None:
            try:
                cat_price = max(0.0, float(raw_cat_price))
            except (ValueError, TypeError):
                cat_price = comp_default_fee
        else:
            cat_price = comp_default_fee

        if min_a == "" or min_a is False:
            min_a = None
        if max_a == "" or max_a is False:
            max_a = None
        if min_a is not None:
            try:
                min_a = int(min_a)
            except (ValueError, TypeError):
                min_a = None
        if max_a is not None:
            try:
                max_a = int(max_a)
            except (ValueError, TypeError):
                max_a = None

        is_open = False
        if isinstance(age_lim, str):
            al_lower = age_lim.strip().lower()
            if any(w in al_lower for w in ["open", "all ages", "any", "no limit"]):
                is_open = True

        # Detect legacy artifact where Group was defaulted to 8-14
        if c_name.lower() == "group" and min_a == 8 and max_a == 14:
            if not desc or not any(w in str(desc).lower() for w in ["year", "yr", "age"]):
                is_open = True

        if is_open:
            min_a = None
            max_a = None
            age_lim = "Open for all ages"
        elif min_a is None and max_a is None and not age_lim:
            min_a = None
            max_a = None
            age_lim = "Open for all ages"
        else:
            if (min_a is None or max_a is None) and age_lim:
                p_min, p_max = parse_age_limit(age_lim)
                if min_a is None and p_min is not None:
                    min_a = p_min
                if max_a is None and p_max is not None:
                    max_a = p_max

            if min_a is not None and max_a is not None:
                age_lim = f"{min_a}-{max_a} years"
            elif min_a is not None:
                age_lim = f"{min_a}+ years"
            elif max_a is not None:
                age_lim = f"Up to {max_a} years"
            else:
                age_lim = "Open for all ages"

        normalized_cats.append({
            "name": c_name,
            "min_age": min_a,
            "max_age": max_a,
            "age_limit": age_lim,
            "description": desc,
            "price": cat_price,
            "entry_fee": cat_price,
            "fee": cat_price,
            "participation_fee": cat_price,
        })

    # If categories was not provided, but category string exists
    if not normalized_cats:
        c_str = str(comp_dict.get("category") or "General").strip() or "General"
        min_a = comp_dict.get("min_age")
        max_a = comp_dict.get("max_age")
        age_lim = comp_dict.get("age_limit")
        if (min_a is None or max_a is None) and age_lim:
            p_min, p_max = parse_age_limit(age_lim)
            if min_a is None and p_min is not None:
                min_a = p_min
            if max_a is None and p_max is not None:
                max_a = p_max
        if not age_lim:
            if min_a is not None and max_a is not None:
                age_lim = f"{min_a}-{max_a} years"
            elif min_a is not None:
                age_lim = f"{min_a}+ years"
            elif max_a is not None:
                age_lim = f"Up to {max_a} years"
            else:
                age_lim = "Open for all ages"
        normalized_cats.append({
            "name": c_str,
            "min_age": min_a,
            "max_age": max_a,
            "age_limit": age_lim,
            "description": None,
            "price": comp_default_fee,
            "entry_fee": comp_default_fee,
            "fee": comp_default_fee,
            "participation_fee": comp_default_fee,
        })

    comp_dict["categories"] = normalized_cats
    if normalized_cats and (not comp_dict.get("category") or comp_dict.get("category") == "General"):
        comp_dict["category"] = normalized_cats[0]["name"]

    return comp_dict

router = APIRouter()

@router.post("/")
async def create_competition(req: CompetitionCreateReq, admin: dict = Depends(get_current_admin)):
    """Creates a new advanced competition with rules, criteria, dynamic fields, and card/banner images."""
    comp_dict = req.model_dump()
    comp_dict = normalize_competition_categories(comp_dict)

    # Normalize category configurations (multiple categories with category-specific age limits)
    comp_dict = normalize_competition_categories(comp_dict)

    # Normalize submission fields according to enabled options (file, video link, audio mp3)
    comp_dict = normalize_submission_settings(comp_dict, is_update=False)

    # Sync card and banner image aliases
    if comp_dict.get("card_image_url") and not comp_dict.get("image_url"):
        comp_dict["image_url"] = comp_dict["card_image_url"]
    elif comp_dict.get("image_url") and not comp_dict.get("card_image_url"):
        comp_dict["card_image_url"] = comp_dict["image_url"]

    if comp_dict.get("banner_image_url") and not comp_dict.get("banner_url"):
        comp_dict["banner_url"] = comp_dict["banner_image_url"]
    elif comp_dict.get("banner_url") and not comp_dict.get("banner_image_url"):
        comp_dict["banner_image_url"] = comp_dict["banner_url"]
    
    # Validation for ranking modes
    if comp_dict.get("audience_voting_enabled") and comp_dict.get("judge_scoring_enabled"):
        w_a = comp_dict.get("audience_vote_weight", 0.0)
        w_j = comp_dict.get("judge_score_weight", 0.0)
        if abs((w_a + w_j) - 1.0) > 0.001 and abs((w_a + w_j) - 100.0) > 0.001:
            raise HTTPException(status_code=400, detail="Combined weights must total 1.0 or 100%")
    elif not comp_dict.get("audience_voting_enabled") and not comp_dict.get("judge_scoring_enabled"):
        raise HTTPException(status_code=400, detail="At least one ranking mode must be enabled.")
        
    comp_dict["voting_status"] = "OPEN" if comp_dict.get("audience_voting_enabled") else "CLOSED"
    comp_dict["judging_status"] = "OPEN" if comp_dict.get("judge_scoring_enabled") else "CLOSED"
    comp_dict["result_status"] = "PENDING"
    comp_dict["registration_status"] = comp_dict.get("registration_status") or "OPEN"
    comp_dict["is_registration_open"] = True if comp_dict.get("is_registration_open") is not False else False
    comp_dict["registered_count"] = int(comp_dict.get("registered_count") or 0)
    
    comp_dict["created_at"] = datetime.now(timezone.utc)
    comp_dict["updated_at"] = datetime.now(timezone.utc)
    
    res = await competition_collection.insert_one(comp_dict)
    comp_dict["_id"] = str(res.inserted_id)
    ShareService.enrich_competition(comp_dict)
    return comp_dict


@router.post("/with-media")
async def create_competition_with_media(
    competition_data: str = Form(..., description="Competition details JSON string matching CompetitionCreateReq"),
    card_image: Optional[UploadFile] = File(None, description="Competition Card / Thumbnail image file"),
    banner_image: Optional[UploadFile] = File(None, description="Competition Banner image file"),
    admin: dict = Depends(get_current_admin),
):
    """
    Creates a new competition and uploads card image and/or banner image to Cloudinary in a single multipart request.
    """
    try:
        parsed_data = json.loads(competition_data)
        req = CompetitionCreateReq.model_validate(parsed_data)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid competition data JSON: {exc}")

    comp_dict = req.model_dump()
    comp_dict = normalize_competition_categories(comp_dict)

    # Upload Card Image if provided
    if card_image and card_image.filename:
        card_bytes = await card_image.read()
        if card_bytes and len(card_bytes) > 0:
            uploaded_card_url = upload_image(
                card_bytes,
                folder="eventora/competitions/cards",
                filename=card_image.filename,
            )
            if uploaded_card_url:
                comp_dict["card_image_url"] = uploaded_card_url
                comp_dict["image_url"] = uploaded_card_url

    # Upload Banner Image if provided
    if banner_image and banner_image.filename:
        banner_bytes = await banner_image.read()
        if banner_bytes and len(banner_bytes) > 0:
            uploaded_banner_url = upload_image(
                banner_bytes,
                folder="eventora/competitions/banners",
                filename=banner_image.filename,
            )
            if uploaded_banner_url:
                comp_dict["banner_url"] = uploaded_banner_url
                comp_dict["banner_image_url"] = uploaded_banner_url

    # Sync card/banner URLs
    if comp_dict.get("card_image_url") and not comp_dict.get("image_url"):
        comp_dict["image_url"] = comp_dict["card_image_url"]
    elif comp_dict.get("image_url") and not comp_dict.get("card_image_url"):
        comp_dict["card_image_url"] = comp_dict["image_url"]

    if comp_dict.get("banner_image_url") and not comp_dict.get("banner_url"):
        comp_dict["banner_url"] = comp_dict["banner_image_url"]
    elif comp_dict.get("banner_url") and not comp_dict.get("banner_image_url"):
        comp_dict["banner_image_url"] = comp_dict["banner_url"]

    # Validation for ranking modes
    if comp_dict.get("audience_voting_enabled") and comp_dict.get("judge_scoring_enabled"):
        w_a = comp_dict.get("audience_vote_weight", 0.0)
        w_j = comp_dict.get("judge_score_weight", 0.0)
        if abs((w_a + w_j) - 1.0) > 0.001 and abs((w_a + w_j) - 100.0) > 0.001:
            raise HTTPException(status_code=400, detail="Combined weights must total 1.0 or 100%")
    elif not comp_dict.get("audience_voting_enabled") and not comp_dict.get("judge_scoring_enabled"):
        raise HTTPException(status_code=400, detail="At least one ranking mode must be enabled.")

    comp_dict["voting_status"] = "OPEN" if comp_dict.get("audience_voting_enabled") else "CLOSED"
    comp_dict["judging_status"] = "OPEN" if comp_dict.get("judge_scoring_enabled") else "CLOSED"
    comp_dict["result_status"] = "PENDING"
    comp_dict["registration_status"] = comp_dict.get("registration_status") or "OPEN"
    comp_dict["is_registration_open"] = True if comp_dict.get("is_registration_open") is not False else False
    comp_dict["registered_count"] = int(comp_dict.get("registered_count") or 0)

    comp_dict["created_at"] = datetime.now(timezone.utc)
    comp_dict["updated_at"] = datetime.now(timezone.utc)

    # Normalize submission fields according to enabled options (file, video link, audio mp3)
    comp_dict = normalize_submission_settings(comp_dict, is_update=False)

    res = await competition_collection.insert_one(comp_dict)
    comp_dict["_id"] = str(res.inserted_id)
    ShareService.enrich_competition(comp_dict)
    return comp_dict


@router.post("/upload-card")
async def upload_competition_card(
    file: UploadFile = File(...),
    admin: dict = Depends(get_current_admin),
):
    """Uploads a competition card / thumbnail image to Cloudinary and returns secure URL."""
    contents = await file.read()
    if not contents or len(contents) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    url = upload_image(contents, folder="eventora/competitions/cards", filename=file.filename)
    if not url:
        raise HTTPException(status_code=500, detail="Failed to upload card image to storage.")
    return {
        "url": url,
        "card_image_url": url,
        "image_url": url,
        "filename": file.filename,
    }


@router.post("/upload-banner")
async def upload_competition_banner(
    file: UploadFile = File(...),
    admin: dict = Depends(get_current_admin),
):
    """Uploads a competition banner image to Cloudinary and returns secure URL."""
    contents = await file.read()
    if not contents or len(contents) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    url = upload_image(contents, folder="eventora/competitions/banners", filename=file.filename)
    if not url:
        raise HTTPException(status_code=500, detail="Failed to upload banner image to storage.")
    return {
        "url": url,
        "banner_url": url,
        "banner_image_url": url,
        "filename": file.filename,
    }


@router.post("/upload-share-image")
async def upload_competition_share_image(
    file: UploadFile = File(...),
    admin: dict = Depends(get_current_admin),
):
    """Uploads a competition social share / OG image to Cloudinary and returns secure URL."""
    contents = await file.read()
    if not contents or len(contents) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    url = upload_image(contents, folder="eventora/competitions/shares", filename=file.filename)
    if not url:
        raise HTTPException(status_code=500, detail="Failed to upload share image to storage.")
    return {
        "url": url,
        "share_image_url": url,
        "filename": file.filename,
    }


@router.post("/upload-image")
async def upload_competition_image(
    file: UploadFile = File(...),
    image_type: Optional[str] = Query("card", description="Image target type: 'card' or 'banner'"),
    admin: dict = Depends(get_current_admin),
):
    """General image uploader for competitions (supports card or banner)."""
    contents = await file.read()
    if not contents or len(contents) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    folder = "eventora/competitions/banners" if image_type == "banner" else "eventora/competitions/cards"
    url = upload_image(contents, folder=folder, filename=file.filename)
    if not url:
        raise HTTPException(status_code=500, detail="Failed to upload image to storage.")
    return {
        "url": url,
        "image_type": image_type,
        "card_image_url": url if image_type != "banner" else None,
        "banner_url": url if image_type == "banner" else None,
        "filename": file.filename,
    }


@router.get("/")
async def list_competitions(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    admin: dict = Depends(get_current_admin),
):
    """List competitions for Admin with pagination."""
    comps = await competition_collection.find().sort("created_at", -1).skip(skip).limit(limit).to_list(length=limit)
    for c in comps:
        c["_id"] = str(c["_id"])
        enrich_competition_submission_config(c)
        ShareService.enrich_competition(c)
    return comps

@router.get("/{comp_id}")
async def get_competition(comp_id: str, admin: dict = Depends(get_current_admin)):
    """Fetch single competition details for Admin."""
    try:
        c_id = ObjectId(comp_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid competition ID")
    comp = await competition_collection.find_one({"_id": c_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")
    comp["_id"] = str(comp["_id"])
    comp = enrich_competition_submission_config(comp)
    ShareService.enrich_competition(comp)
    return comp

@router.patch("/{comp_id}")
@router.put("/{comp_id}")
async def update_competition(comp_id: str, req: CompetitionUpdateReq, admin: dict = Depends(get_current_admin)):
    """Updates competition fields."""
    try:
        c_id = ObjectId(comp_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid competition ID")

    update_data = req.model_dump(exclude_unset=True)
    if not update_data:
        return {"message": "No fields to update"}

    # Sync card and banner image aliases
    if "card_image_url" in update_data and "image_url" not in update_data:
        update_data["image_url"] = update_data["card_image_url"]
    elif "image_url" in update_data and "card_image_url" not in update_data:
        update_data["card_image_url"] = update_data["image_url"]

    if "banner_image_url" in update_data and "banner_url" not in update_data:
        update_data["banner_url"] = update_data["banner_image_url"]
    elif "banner_url" in update_data and "banner_image_url" not in update_data:
        update_data["banner_image_url"] = update_data["banner_url"]

    # Handle categories normalization
    if "categories" in update_data:
        existing_comp = await competition_collection.find_one({"_id": c_id})
        cur_default_fee = float(
            update_data.get("participation_fee")
            if update_data.get("participation_fee") is not None
            else (existing_comp.get("participation_fee", 0.0) if existing_comp else 0.0)
        )
        normalize_competition_categories(update_data, default_fee=cur_default_fee)

    # Handle submission field toggles / formats update
    submission_keys = [
        "allow_file_upload",
        "allow_video_link",
        "allow_audio_upload",
        "submission_formats",
        "submission_format_config",
        "dynamic_submission_fields",
    ]
    if any(k in update_data for k in submission_keys):
        existing_comp = await competition_collection.find_one({"_id": c_id})
        if not existing_comp:
            raise HTTPException(status_code=404, detail="Competition not found")

        merged_for_norm = dict(existing_comp)
        merged_for_norm.update(update_data)
        normalized = normalize_submission_settings(merged_for_norm, is_update=False)

        update_data["allow_file_upload"] = normalized["allow_file_upload"]
        update_data["allow_video_link"] = normalized["allow_video_link"]
        update_data["allow_audio_upload"] = normalized["allow_audio_upload"]
        update_data["submission_formats"] = normalized["submission_formats"]
        update_data["submission_format_config"] = normalized["submission_format_config"]
        update_data["dynamic_submission_fields"] = normalized["dynamic_submission_fields"]

    # Validation: min_age cannot exceed max_age if both are provided
    if update_data.get("min_age") is not None and update_data.get("max_age") is not None:
        if update_data["min_age"] > update_data["max_age"]:
            raise HTTPException(status_code=400, detail="Minimum age cannot be greater than maximum age.")

    # If min_age or max_age updated at top level, sync into categories if categories was not explicitly updated
    if ("min_age" in update_data or "max_age" in update_data) and "categories" not in update_data:
        existing_c = await competition_collection.find_one({"_id": c_id})
        if existing_c and existing_c.get("categories"):
            cats = [dict(c) for c in existing_c["categories"] if isinstance(c, dict)]
            if len(cats) == 1:
                new_min = update_data.get("min_age", existing_c.get("min_age"))
                new_max = update_data.get("max_age", existing_c.get("max_age"))
                cats[0]["min_age"] = new_min
                cats[0]["max_age"] = new_max
                if new_min is not None and new_max is not None:
                    cats[0]["age_limit"] = f"{new_min}-{new_max} years"
                elif new_min is not None:
                    cats[0]["age_limit"] = f"{new_min}+ years"
                elif new_max is not None:
                    cats[0]["age_limit"] = f"Up to {new_max} years"
                else:
                    cats[0]["age_limit"] = "Open for all ages"
                update_data["categories"] = cats
        
    if "judging_status" in update_data and update_data["judging_status"]:
        status_val = update_data["judging_status"].strip().upper()
        update_data["judging_status"] = status_val
        if status_val == "OPEN":
            update_data["judge_scoring_enabled"] = True
    elif "judge_scoring_enabled" in update_data:
        update_data["judging_status"] = "OPEN" if update_data["judge_scoring_enabled"] else "CLOSED"

    if "voting_status" in update_data and update_data["voting_status"]:
        status_val = update_data["voting_status"].strip().upper()
        update_data["voting_status"] = status_val
        if status_val == "OPEN":
            update_data["audience_voting_enabled"] = True
    elif "audience_voting_enabled" in update_data:
        update_data["voting_status"] = "OPEN" if update_data["audience_voting_enabled"] else "CLOSED"
    if "is_registration_open" in update_data:
        if update_data["is_registration_open"] is False:
            update_data["registration_status"] = "CLOSED"
        elif "registration_status" not in update_data:
            update_data["registration_status"] = "OPEN"
    elif "registration_status" in update_data and update_data["registration_status"]:
        update_data["is_registration_open"] = (update_data["registration_status"].strip().upper() == "OPEN")
        
    update_data["updated_at"] = datetime.now(timezone.utc)
    
    res = await competition_collection.update_one(
        {"_id": c_id},
        {"$set": update_data}
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Competition not found")
        
    updated_comp = await competition_collection.find_one({"_id": c_id})
    if updated_comp:
        updated_comp["_id"] = str(updated_comp["_id"])
        updated_comp = enrich_competition_submission_config(updated_comp)
        
    return {
        "message": "Competition updated successfully",
        "competition": updated_comp,
        **(updated_comp or {})
    }


@router.post("/{comp_id}/upload-card")
async def upload_card_to_competition(
    comp_id: str,
    file: UploadFile = File(...),
    admin: dict = Depends(get_current_admin),
):
    """Uploads card/thumbnail image and attaches directly to the specified competition."""
    try:
        c_id = ObjectId(comp_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid competition ID")
    contents = await file.read()
    if not contents or len(contents) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    url = upload_image(contents, folder="eventora/competitions/cards", filename=file.filename)
    if not url:
        raise HTTPException(status_code=500, detail="Failed to upload card image to storage.")
    res = await competition_collection.update_one(
        {"_id": c_id},
        {"$set": {"card_image_url": url, "image_url": url, "updated_at": datetime.now(timezone.utc)}}
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Competition not found")
    return {"message": "Card image uploaded and updated successfully", "card_image_url": url, "image_url": url}


@router.post("/{comp_id}/upload-banner")
async def upload_banner_to_competition(
    comp_id: str,
    file: UploadFile = File(...),
    admin: dict = Depends(get_current_admin),
):
    """Uploads banner image and attaches directly to the specified competition."""
    try:
        c_id = ObjectId(comp_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid competition ID")
    contents = await file.read()
    if not contents or len(contents) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    url = upload_image(contents, folder="eventora/competitions/banners", filename=file.filename)
    if not url:
        raise HTTPException(status_code=500, detail="Failed to upload banner image to storage.")
    res = await competition_collection.update_one(
        {"_id": c_id},
        {"$set": {"banner_url": url, "banner_image_url": url, "updated_at": datetime.now(timezone.utc)}}
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Competition not found")
    return {"message": "Banner image uploaded and updated successfully", "banner_url": url, "banner_image_url": url}


@router.post("/{comp_id}/upload-share-image")
async def upload_share_image_to_competition(
    comp_id: str,
    file: UploadFile = File(...),
    admin: dict = Depends(get_current_admin),
):
    """Uploads social share / OG image and attaches directly to the specified competition."""
    try:
        c_id = ObjectId(comp_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid competition ID")
    contents = await file.read()
    if not contents or len(contents) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    url = upload_image(contents, folder="eventora/competitions/shares", filename=file.filename)
    if not url:
        raise HTTPException(status_code=500, detail="Failed to upload social share image to storage.")
    res = await competition_collection.update_one(
        {"_id": c_id},
        {"$set": {"share_image_url": url, "updated_at": datetime.now(timezone.utc)}}
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Competition not found")
    return {"message": "Social share image uploaded and updated successfully", "share_image_url": url}

@router.post("/{comp_id}/publish")
async def publish_competition(comp_id: str, admin: dict = Depends(get_current_admin)):
    res = await competition_collection.update_one(
        {"_id": ObjectId(comp_id)}, {"$set": {"is_published": True, "updated_at": datetime.now(timezone.utc)}}
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Competition not found")
    return {"message": "Competition published"}

@router.post("/{comp_id}/unpublish")
async def unpublish_competition(comp_id: str, admin: dict = Depends(get_current_admin)):
    res = await competition_collection.update_one(
        {"_id": ObjectId(comp_id)}, {"$set": {"is_published": False, "updated_at": datetime.now(timezone.utc)}}
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Competition not found")
    return {"message": "Competition unpublished"}

@router.delete("/{comp_id}")
async def delete_competition(comp_id: str, admin: dict = Depends(get_current_admin)):
    """
    16. COMPLETE COMPETITION DELETION
    Secure deletion workflow:
    - Cascades to registrations, submissions, scores, votes, leaderboards.
    - (Future: Call Cloudinary to delete assets mapped in submissions).
    """
    try:
        c_id = ObjectId(comp_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid ID")
        
    comp = await competition_collection.find_one({"_id": c_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")
        
    # Cascade Deletes
    await competition_submission_collection.delete_many({"competition_id": comp_id})
    await competition_registration_collection.delete_many({"competition_id": comp_id})
    await judge_score_collection.delete_many({"competition_id": comp_id})
    await audience_vote_collection.delete_many({"competition_id": comp_id})
    await leaderboard_result_collection.delete_many({"competition_id": comp_id})
    
    await competition_collection.delete_one({"_id": c_id})
    
    return {"message": "Competition and all associated records deleted securely."}

@router.post("/{comp_id}/recalculate-rankings")
async def recalculate_rankings(comp_id: str, admin: dict = Depends(get_current_admin)):
    """Aggregates scores and updates the leaderboard."""
    comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")
        
    # Group by submission_id
    pipeline = [
        {"$match": {"competition_id": comp_id}},
        {"$group": {
            "_id": "$submission_id",
            "total_judge_score": {"$sum": "$total_score"},
            "judge_count": {"$sum": 1}
        }}
    ]
    
    score_agg = await judge_score_collection.aggregate(pipeline).to_list(length=1000)
    
    # Clean previous leaderboard
    await leaderboard_result_collection.delete_many({"competition_id": comp_id})
    
    docs = []
    for s in score_agg:
        sub = await competition_submission_collection.find_one({"_id": ObjectId(s["_id"]) if ObjectId.is_valid(s["_id"]) else s["_id"]})
        user_email = sub.get("user_email") if sub else ""
        reg = await competition_registration_collection.find_one({"competition_id": comp_id, "user_email": user_email}) if user_email else None
        cat = (reg.get("category") if reg else None) or (sub.get("category") if sub else None) or comp.get("category") or "General"
        
        docs.append({
            "competition_id": comp_id,
            "submission_id": s["_id"],
            "participant_id": user_email,
            "category": cat,
            "total_score": s["total_judge_score"],
            "final_score": s["total_judge_score"],
            "rank": 0,
            "category_rank": 0,
        })
        
    if not docs:
        return {"message": "No scores to calculate."}
        
    # Sort and rank overall
    docs.sort(key=lambda x: x["total_score"], reverse=True)
    current_rank = 1
    for i, doc in enumerate(docs):
        if i > 0 and docs[i]["total_score"] == docs[i-1]["total_score"]:
            doc["rank"] = docs[i-1]["rank"]
        else:
            doc["rank"] = current_rank
        current_rank += 1

    # Category-specific ranking
    cat_groups: Dict[str, list] = {}
    for doc in docs:
        c_k = doc.get("category") or "General"
        cat_groups.setdefault(c_k, []).append(doc)
    for c_k, c_docs in cat_groups.items():
        c_docs.sort(key=lambda x: x["total_score"], reverse=True)
        c_rank = 1
        for i, cd in enumerate(c_docs):
            if i > 0 and cd["total_score"] == c_docs[i-1]["total_score"]:
                cd["category_rank"] = c_docs[i-1]["category_rank"]
            else:
                cd["category_rank"] = c_rank
            c_rank += 1
            
    await leaderboard_result_collection.insert_many(docs)
    return {"message": "Rankings recalculated successfully", "total_ranked": len(docs)}

@router.post("/{comp_id}/judging/lock")
async def lock_scores(comp_id: str, admin: dict = Depends(get_current_admin)):
    """Locks all scores for a competition so judges cannot casually edit them."""
    res = await judge_score_collection.update_many(
        {"competition_id": comp_id, "is_locked": {"$ne": True}},
        {"$set": {
            "is_locked": True, 
            "locked_by": admin.get("email"),
            "locked_at": datetime.now(timezone.utc)
        }}
    )
    return {"message": "Scores locked successfully.", "locked_count": res.modified_count}

@router.post("/{comp_id}/results/approve")
async def approve_results(comp_id: str, admin: dict = Depends(get_current_admin)):
    """
    Recalculates the leaderboard from locked scores, generates leaderboard entries,
    and approves the official result snapshot.
    """
    comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")
        
    pipeline = [
        {"$match": {"competition_id": comp_id, "is_locked": True}},
        {"$group": {
            "_id": "$submission_id",
            "total_judge_score": {"$sum": "$total_score"},
            "judge_count": {"$sum": 1}
        }}
    ]
    
    score_agg = await judge_score_collection.aggregate(pipeline).to_list(length=1000)
    await leaderboard_result_collection.delete_many({"competition_id": comp_id})
    
    docs = []
    for s in score_agg:
        sub = await competition_submission_collection.find_one({"_id": ObjectId(s["_id"]) if ObjectId.is_valid(s["_id"]) else s["_id"]})
        user_email = sub.get("user_email") if sub else ""
        user_info = await user_collection.find_one({"email": user_email}) if user_email else None
        p_name = (user_info.get("full_name") or user_info.get("name") or sub.get("name") or user_email.split("@")[0].title()) if user_email else "Contestant"
        reg = await competition_registration_collection.find_one({"competition_id": comp_id, "user_email": user_email}) if user_email else None
        cat = (reg.get("category") if reg else None) or (sub.get("category") if sub else None) or comp.get("category") or "General"
        
        docs.append({
            "competition_id": comp_id,
            "submission_id": s["_id"],
            "participant_id": user_email,
            "email": user_email,
            "name": p_name,
            "category": cat,
            "total_score": s["total_judge_score"],
            "final_score": s["total_judge_score"],
            "rank": 0,
            "category_rank": 0,
            "status": "APPROVED"
        })
        
    category_leaderboards = {}
    if docs:
        docs.sort(key=lambda x: x["total_score"], reverse=True)
        current_rank = 1
        for i, doc in enumerate(docs):
            if i > 0 and docs[i]["total_score"] == docs[i-1]["total_score"]:
                doc["rank"] = docs[i-1]["rank"]
            else:
                doc["rank"] = current_rank
            current_rank += 1

        # Calculate category-wise leaderboards
        cat_groups = {}
        for d in docs:
            c_k = d.get("category") or "General"
            cat_groups.setdefault(c_k, []).append(d)
        for c_k, c_docs in cat_groups.items():
            c_docs.sort(key=lambda x: x["total_score"], reverse=True)
            c_rank = 1
            for i, cd in enumerate(c_docs):
                if i > 0 and cd["total_score"] == c_docs[i-1]["total_score"]:
                    cd["category_rank"] = c_docs[i-1]["category_rank"]
                else:
                    cd["category_rank"] = c_rank
                c_rank += 1
            category_leaderboards[c_k] = [
                {**x, "rank": x["category_rank"]} for x in c_docs
            ]

        await leaderboard_result_collection.insert_many(docs)

    # Approve snapshot if exists
    from app.core.database import db
    result_snapshots = db["result_snapshots"]
    snapshot = await result_snapshots.find_one({"competition_id": comp_id, "is_published": False})
    if snapshot:
        await result_snapshots.update_one(
            {"_id": snapshot["_id"]},
            {"$set": {
                "is_approved": True,
                "approved_by": admin.get("email"),
                "approved_at": datetime.now(timezone.utc),
                "leaderboard": docs,
                "category_leaderboards": category_leaderboards,
                "categories": list(category_leaderboards.keys())
            }}
        )
    else:
        await result_snapshots.insert_one({
            "competition_id": comp_id,
            "is_approved": True,
            "is_published": False,
            "approved_by": admin.get("email"),
            "approved_at": datetime.now(timezone.utc),
            "leaderboard": docs,
            "category_leaderboards": category_leaderboards,
            "categories": list(category_leaderboards.keys())
        })
    
    await competition_collection.update_one(
        {"_id": ObjectId(comp_id)},
        {"$set": {"result_status": "APPROVED", "results_approved_at": datetime.now(timezone.utc)}}
    )
    return {"message": "Results approved and Leaderboard generated successfully.", "total_ranked": len(docs), "category_leaderboards": category_leaderboards}

@router.post("/{comp_id}/results/publish")
async def publish_results(comp_id: str, admin: dict = Depends(get_current_admin)):
    """Publishes the approved leaderboard to the public and dispatches notifications."""
    from app.core.database import db
    result_snapshots = db["result_snapshots"]
    
    snapshot = await result_snapshots.find_one({"competition_id": comp_id, "is_approved": True})
    if snapshot:
        await result_snapshots.update_one(
            {"_id": snapshot["_id"]},
            {"$set": {"is_published": True, "published_by": admin.get("email"), "published_at": datetime.now(timezone.utc)}}
        )

    res = await competition_collection.update_one(
        {"_id": ObjectId(comp_id)},
        {"$set": {
            "result_status": "PUBLISHED",
            "results_published": True,
            "score_visible_for_public": True,
            "results_published_at": datetime.now(timezone.utc)
        }}
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Competition not found")
    _invalidate_comp_public_caches(str(comp_id))

    # Authoritative trigger: COMPETITION_RESULT & LEADERBOARD_UPDATE
    try:
        from app.services.notification_service import NotificationService
        from app.core.notification_types import NotificationType, NotificationPriority, SoundCategory

        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
        comp_title = comp.get("title", "Competition") if comp else "Competition"

        regs = await competition_registration_collection.find({"competition_id": comp_id}).to_list(2000)
        subs = await competition_submission_collection.find({"competition_id": comp_id}).to_list(2000)
        recipients = list(set([r["user_email"] for r in regs if r.get("user_email")] + [s["user_email"] for s in subs if s.get("user_email")]))

        if recipients:
            await NotificationService.create_bulk_notifications(
                recipient_emails=recipients,
                notification_type=NotificationType.COMPETITION_RESULT,
                title=f"Results Published: {comp_title}",
                message=f"The official results and leaderboard rankings for '{comp_title}' are now published!",
                resource_type="competition",
                resource_id=comp_id,
                action_url=f"/competitions/{comp_id}/results",
                priority=NotificationPriority.HIGH,
                sound_category=SoundCategory.SUCCESS,
                dedup_prefix=f"comp_result_{comp_id}",
            )
    except Exception:
        pass

    # Broadcast real-time update
    try:
        from app.core.websocket import ws_manager
        await ws_manager.broadcast_to_competition(str(comp_id), {
            "event": "results_published",
            "type": "RESULTS_PUBLISHED",
            "competition_id": str(comp_id),
            "results_published": True,
            "result_status": "PUBLISHED",
            "score_visible_for_public": True,
            "timestamp": datetime.now(timezone.utc).isoformat()
        })
    except Exception:
        pass

    return {"message": "Results published successfully."}


@router.patch("/{comp_id}/toggle-public-scores")
@router.post("/{comp_id}/toggle-public-scores")
async def toggle_public_scores(
    comp_id: str,
    enabled: Optional[bool] = Query(None),
    admin: dict = Depends(get_current_admin)
):
    """
    Super Admin switch: Score visible for public (ON / OFF).
    When OFF: Scores remain private to individual contestants; public leaderboard hides scores.
    When ON: The complete official leaderboard and scores are public for everyone.
    """
    try:
        c_oid = ObjectId(comp_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid competition ID")

    comp = await competition_collection.find_one({"_id": c_oid})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    current_val = bool(comp.get("score_visible_for_public", comp.get("results_published", False)))
    new_val = (not current_val) if enabled is None else bool(enabled)

    await competition_collection.update_one(
        {"_id": c_oid},
        {
            "$set": {
                "score_visible_for_public": new_val,
                "results_published": new_val,
                "result_status": "PUBLISHED" if new_val else "PENDING",
                "scores_visibility_updated_at": datetime.now(timezone.utc).isoformat(),
                "scores_visibility_updated_by": admin.get("email") or "admin"
            }
        }
    )
    _invalidate_comp_public_caches(str(comp_id))
    # Broadcast real-time update
    try:
        from app.core.websocket import ws_manager
        await ws_manager.broadcast_to_competition(str(comp_id), {
            "event": "scores_visibility_changed",
            "type": "SCORES_VISIBILITY_CHANGED",
            "competition_id": str(comp_id),
            "score_visible_for_public": new_val,
            "results_published": new_val,
            "result_status": "PUBLISHED" if new_val else "PENDING",
            "timestamp": datetime.now(timezone.utc).isoformat()
        })
    except Exception:
        pass

    return {
        "success": True,
        "score_visible_for_public": new_val,
        "results_published": new_val,
        "message": f"Score visible for public is now {'ON (Public)' if new_val else 'OFF (Private)'}."
    }

# ══════════════════════════════════════════════
# LIVE SESSION PIN MANAGEMENT (Admin)
# ══════════════════════════════════════════════

@router.post("/{comp_id}/session/open")
async def open_judging_session(comp_id: str, pin: str = None, admin: dict = Depends(get_current_admin)):
    """Opens a live judging session. Optionally sets a PIN judges must enter to score."""
    from app.core.database import judging_session_collection
    
    clean_cid = str(comp_id).strip()
    comp_matches = [clean_cid]
    if ObjectId.is_valid(clean_cid):
        comp_matches.append(ObjectId(clean_cid))

    clean_pin = pin.strip() if (pin and str(pin).strip()) else None

    if ObjectId.is_valid(clean_cid):
        await competition_collection.update_one(
            {"_id": ObjectId(clean_cid)},
            {"$set": {"judging_status": "OPEN", "judge_scoring_enabled": True}}
        )

    existing = await judging_session_collection.find_one({"competition_id": {"$in": comp_matches}, "status": "OPEN"})
    if existing:
        if clean_pin:
            await judging_session_collection.update_one(
                {"_id": existing["_id"]},
                {"$set": {"pin": clean_pin, "updated_at": datetime.now(timezone.utc)}}
            )
            return {"message": f"Judging session is active. PIN updated to {clean_pin}.", "pin_required": True, "judging_status": "OPEN"}
        return {"message": "Judging session is already active.", "pin_required": bool(existing.get("pin")), "judging_status": "OPEN"}
    
    doc = {
        "competition_id": clean_cid,
        "status": "OPEN",
        "pin": clean_pin,
        "verified_judges": [],
        "opened_by": admin.get("email"),
        "opened_at": datetime.now(timezone.utc)
    }
    await judging_session_collection.insert_one(doc)
    return {"message": "Live judging session opened successfully.", "pin_required": bool(clean_pin), "judging_status": "OPEN"}

@router.post("/{comp_id}/session/close")
async def close_judging_session(comp_id: str, admin: dict = Depends(get_current_admin)):
    """Closes the live judging session."""
    from app.core.database import judging_session_collection
    
    clean_cid = str(comp_id).strip()
    comp_matches = [clean_cid]
    if ObjectId.is_valid(clean_cid):
        comp_matches.append(ObjectId(clean_cid))
        await competition_collection.update_one(
            {"_id": ObjectId(clean_cid)},
            {"$set": {"judging_status": "CLOSED"}}
        )

    await judging_session_collection.update_many(
        {"competition_id": {"$in": comp_matches}, "status": "OPEN"},
        {"$set": {"status": "CLOSED", "closed_at": datetime.now(timezone.utc)}}
    )
    return {"message": "Live judging session closed successfully.", "judging_status": "CLOSED"}

# ══════════════════════════════════════════════
# ADMIN: JUDGING PROGRESS DASHBOARD
# ══════════════════════════════════════════════

@router.get("/{comp_id}/judging/progress")
async def judging_progress(comp_id: str, admin: dict = Depends(get_current_admin)):
    """Returns detailed judging progress for admin dashboard."""
    from app.core.database import (
        judge_assignment_collection, judge_score_collection, 
        competition_submission_collection, coi_skip_collection
    )
    
    comp_matches = [str(comp_id)]
    if ObjectId.is_valid(str(comp_id)):
        comp_matches.append(ObjectId(str(comp_id)))

    total_judges = await judge_assignment_collection.count_documents({"competition_id": {"$in": comp_matches}})
    total_subs = await competition_submission_collection.count_documents({
        "competition_id": {"$in": comp_matches},
        "status": {"$in": ["SUBMITTED", "APPROVED"]}
    })
    total_scores = await judge_score_collection.count_documents({"competition_id": {"$in": comp_matches}})
    locked_scores = await judge_score_collection.count_documents({"competition_id": {"$in": comp_matches}, "is_locked": True})
    total_skips = await coi_skip_collection.count_documents({"competition_id": {"$in": comp_matches}})
    
    expected_total = total_judges * total_subs
    completed = total_scores + total_skips
    
    # Per-judge breakdown
    judges = await judge_assignment_collection.find({"competition_id": {"$in": comp_matches}}).to_list(500)
    judge_details = []
    for j in judges:
        email = str(j.get("judge_email") or "").strip().lower()
        if not email:
            continue
        email_rx = {"$regex": f"^{re.escape(email)}$", "$options": "i"}
        scored = await judge_score_collection.count_documents({"competition_id": {"$in": comp_matches}, "judge_email": email_rx})
        skipped = await coi_skip_collection.count_documents({"competition_id": {"$in": comp_matches}, "judge_email": email_rx})
        judge_details.append({
            "judge_email": email,
            "scored": scored,
            "skipped": skipped,
            "pending": max(0, total_subs - scored - skipped),
            "completion_pct": round((scored + skipped) / total_subs * 100, 1) if total_subs > 0 else 0
        })
    
    from app.core.database import judging_session_collection
    active_session = await judging_session_collection.find_one({"competition_id": {"$in": comp_matches}, "status": "OPEN"})
    session_active = bool(active_session)
    session_pin_required = bool(active_session.get("pin")) if active_session else False

    comp_doc = await competition_collection.find_one({"_id": ObjectId(str(comp_id)) if ObjectId.is_valid(str(comp_id)) else str(comp_id)})
    judging_status = comp_doc.get("judging_status", "OPEN" if comp_doc.get("judge_scoring_enabled") else "CLOSED") if comp_doc else "OPEN"
    voting_status = comp_doc.get("voting_status", "OPEN" if comp_doc.get("audience_voting_enabled") else "CLOSED") if comp_doc else "OPEN"

    return {
        "session_active": session_active,
        "session_pin_required": session_pin_required,
        "judging_status": judging_status,
        "voting_status": voting_status,
        "total_judges": total_judges,
        "total_contestants": total_subs,
        "total_scores_submitted": total_scores,
        "total_scores_locked": locked_scores,
        "total_coi_skips": total_skips,
        "expected_total_scores": expected_total,
        "overall_completion_pct": round(completed / expected_total * 100, 1) if expected_total > 0 else 0,
        "judges": judge_details,
        "judge_details": judge_details
    }

# ══════════════════════════════════════════════
# ADMIN: VIEW CONTESTANT FEEDBACKS
# ══════════════════════════════════════════════

@router.get("/{comp_id}/feedbacks")
async def list_feedbacks(comp_id: str, admin: dict = Depends(get_current_admin)):
    """Lists all judge feedbacks for a competition."""
    from app.core.database import judge_feedback_collection
    feedbacks = await judge_feedback_collection.find({"competition_id": comp_id}).to_list(length=1000)
    for f in feedbacks:
        f["_id"] = str(f["_id"])
    return feedbacks

# ══════════════════════════════════════════════
# EXPORT PARTICIPANTS (PDF)
# ══════════════════════════════════════════════

@router.get("/{comp_id}/participants/export-pdf")
async def export_participants_pdf(comp_id: str, admin: dict = Depends(get_current_admin)):
    """Downloads a PDF report of all registered participants, only if registration is closed."""
    from app.core.database import competition_collection, competition_submission_collection, user_collection
    from app.services.pdf_generator import PDFGenerator
    from fastapi.responses import Response
    from bson import ObjectId
    
    comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found.")
        
    # Check if registration is closed
    reg_deadline = comp.get("registration_deadline")
    if not reg_deadline:
        raise HTTPException(status_code=400, detail="Registration deadline is not set for this competition.")
        
    # Ensure timezone awareness for comparison
    if reg_deadline.tzinfo is None:
        reg_deadline = reg_deadline.replace(tzinfo=timezone.utc)
        
    if datetime.now(timezone.utc) <= reg_deadline:
        raise HTTPException(
            status_code=400, 
            detail="Registration is still open. You can download the PDF once it closes."
        )
        
    # Fetch all successful submissions
    submissions = await competition_submission_collection.find({
        "competition_id": comp_id,
        "status": {"$in": ["APPROVED", "SUBMITTED"]}
    }).to_list(length=5000)
    
    if not submissions:
        raise HTTPException(status_code=404, detail="No participants found for this competition.")
        
    # Fetch user details
    participants_data = []
    for sub in submissions:
        user = await user_collection.find_one({"email": sub.get("user_email")}) if sub.get("user_email") else None
        if user:
            is_v = bool(
                user.get("is_verified")
                or user.get("is_id_verified")
                or user.get("is_govt_id_verified")
                or user.get("verified_badge")
                or user.get("verified_tick")
                or user.get("kyc_status") == "VERIFIED"
            )
            v_tag = " [VERIFIED]" if is_v else ""
            participants_data.append({
                "name": str((user.get("name") or user.get("full_name") or "Participant") + v_tag),
                "email": str(user.get("email", "")),
                "phone": str(user.get("phone_number") or user.get("phone") or "N/A"),
                "status": str(sub.get("status", "")),
                "is_verified": is_v,
                "verified_badge": is_v,
                "verified_tick": is_v
            })
        else:
            participants_data.append({
                "name": str(sub.get("participant_name") or sub.get("name") or sub.get("user_email") or "Participant"),
                "email": str(sub.get("user_email", "")),
                "phone": str(sub.get("phone_number") or sub.get("phone") or "N/A"),
                "status": str(sub.get("status", "")),
                "is_verified": False,
                "verified_badge": False,
                "verified_tick": False
            })
            
    # Generate PDF
    pdf_bytes = PDFGenerator.generate_participants_pdf(comp.get("title", "Competition"), participants_data)
    
    # Return as downloadable file
    headers = {
        'Content-Disposition': f'attachment; filename="participants_{comp_id}.pdf"'
    }
    return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)

# ══════════════════════════════════════════════
# LIFECYCLE CONTROLS
# ══════════════════════════════════════════════

@router.post("/{comp_id}/registration/close")
async def close_competition_registration(
    comp_id: str,
    reason: Optional[str] = Query(None, description="Optional administrative closure reason"),
    admin: dict = Depends(get_current_admin),
):
    """
    Administrative Control: Immediately closes registration for the competition.
    No participant will be able to register through any channel once closed.
    """
    c_id = safe_object_id(comp_id)
    if not c_id:
        raise HTTPException(status_code=400, detail="Invalid competition ID")
    comp = await competition_collection.find_one({"_id": c_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    now = datetime.now(timezone.utc)
    closure_reason = reason or "Registration closed by administrator."
    await competition_collection.update_one(
        {"_id": c_id},
        {"$set": {
            "registration_status": "CLOSED",
            "is_registration_open": False,
            "registration_closed_at": now,
            "registration_closed_by": admin.get("email"),
            "registration_closure_reason": closure_reason,
            "updated_at": now,
        }}
    )
    return {
        "message": "Competition registration has been closed successfully.",
        "competition_id": str(c_id),
        "is_registration_open": False,
        "registration_status": "CLOSED",
        "closure_reason": closure_reason,
        "closed_at": now.isoformat(),
    }


@router.post("/{comp_id}/registration/open")
async def open_competition_registration(
    comp_id: str,
    new_deadline: Optional[datetime] = Query(None, description="Optional new registration deadline"),
    admin: dict = Depends(get_current_admin),
):
    """
    Administrative Control: Re-opens registration for the competition.
    Optionally extends or resets the registration deadline.
    """
    c_id = safe_object_id(comp_id)
    if not c_id:
        raise HTTPException(status_code=400, detail="Invalid competition ID")
    comp = await competition_collection.find_one({"_id": c_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    now = datetime.now(timezone.utc)
    update_set: Dict[str, Any] = {
        "registration_status": "OPEN",
        "is_registration_open": True,
        "registration_opened_at": now,
        "registration_opened_by": admin.get("email"),
        "updated_at": now,
    }
    if new_deadline:
        update_set["registration_deadline"] = new_deadline

    await competition_collection.update_one({"_id": c_id}, {"$set": update_set})

    updated_comp = await competition_collection.find_one({"_id": c_id})
    status_info = evaluate_competition_registration_status(updated_comp)

    return {
        "message": "Competition registration has been opened successfully.",
        "competition_id": str(c_id),
        **status_info,
    }


@router.get("/{comp_id}/registration/status")
async def get_competition_registration_admin_status(
    comp_id: str,
    admin: dict = Depends(get_current_admin),
):
    """
    Administrative Inspection: Returns comprehensive real-time status of registration,
    including open/close state, deadline, participant counts, and capacity limits.
    """
    c_id = safe_object_id(comp_id)
    if not c_id:
        raise HTTPException(status_code=400, detail="Invalid competition ID")
    comp = await competition_collection.find_one({"_id": c_id})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    status_info = evaluate_competition_registration_status(comp)
    total_confirmed = await competition_registration_collection.count_documents({
        "competition_id": str(c_id),
        "status": "CONFIRMED",
    })
    total_pending = await competition_registration_collection.count_documents({
        "competition_id": str(c_id),
        "status": "PENDING",
    })
    return {
        "competition_id": str(c_id),
        "title": comp.get("title"),
        **status_info,
        "metrics": {
            "confirmed_registrations": total_confirmed,
            "pending_registrations": total_pending,
            "total_registered": total_confirmed + total_pending,
        },
    }


@router.post("/{comp_id}/voting/open")
async def open_audience_voting(comp_id: str, admin: dict = Depends(get_current_admin)):
    comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp: raise HTTPException(status_code=404, detail="Competition not found")
    await competition_collection.update_one(
        {"_id": ObjectId(comp_id)},
        {"$set": {"voting_status": "OPEN", "audience_voting_enabled": True}}
    )
    return {"message": "Audience voting opened successfully.", "voting_status": "OPEN"}

@router.post("/{comp_id}/voting/close")
async def close_audience_voting(comp_id: str, admin: dict = Depends(get_current_admin)):
    comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp: raise HTTPException(status_code=404, detail="Competition not found")
        
    await competition_collection.update_one({"_id": ObjectId(comp_id)}, {"$set": {"voting_status": "CLOSED"}})
    return {"message": "Audience voting closed successfully.", "voting_status": "CLOSED"}

@router.post("/{comp_id}/judging/open")
async def open_judge_scoring(comp_id: str, admin: dict = Depends(get_current_admin)):
    comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp: raise HTTPException(status_code=404, detail="Competition not found")
    await competition_collection.update_one(
        {"_id": ObjectId(comp_id)},
        {"$set": {"judging_status": "OPEN", "judge_scoring_enabled": True}}
    )
    return {"message": "Judge scoring opened successfully.", "judging_status": "OPEN"}

@router.post("/{comp_id}/judging/close")
async def close_judge_scoring(comp_id: str, admin: dict = Depends(get_current_admin)):
    comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp: raise HTTPException(status_code=404, detail="Competition not found")
        
    await competition_collection.update_one({"_id": ObjectId(comp_id)}, {"$set": {"judging_status": "CLOSED"}})
    return {"message": "Judge scoring closed successfully.", "judging_status": "CLOSED"}

@router.post("/{comp_id}/finalization/start")
async def start_finalization(comp_id: str, admin: dict = Depends(get_current_admin)):
    """Validates if phases are closed, generates the immutable final ranking snapshot."""
    from app.services.ranking_service import RankingService
    comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp: raise HTTPException(status_code=404, detail="Competition not found")
    
    if comp.get("audience_voting_enabled") and comp.get("voting_status", "OPEN") != "CLOSED":
        raise HTTPException(status_code=400, detail="Audience voting must be closed first.")
    if comp.get("judge_scoring_enabled") and comp.get("judging_status", "OPEN") != "CLOSED":
        raise HTTPException(status_code=400, detail="Judge scoring must be closed first.")
        
    # Get all submissions
    submissions = await competition_submission_collection.find({"competition_id": comp_id, "status": {"$in": ["APPROVED", "SUBMITTED"]}}).to_list(length=5000)
    
    # Get max possible judge score
    max_judge_score = sum(crit.get("max_score", 0) for crit in comp.get("judging_criteria", []))
    
    participants_data = []
    max_audience_votes = 0
    for sub in submissions:
        user_email = sub["user_email"]
        sub_id = str(sub.get("_id", ""))
        vote_match = [{"participant_id": user_email}]
        if sub_id:
            vote_match.append({"participant_id": sub_id})
            vote_match.append({"submission_id": sub_id})
        # Sum voting power
        pipeline = [
            {"$match": {"competition_id": {"$in": [comp_id, str(comp_id)]}, "$or": vote_match}},
            {"$group": {"_id": None, "total": {"$sum": "$voting_power"}}}
        ]
        agg_res = await audience_vote_collection.aggregate(pipeline).to_list(1)
        votes = agg_res[0]["total"] if agg_res else 0
        
        if votes > max_audience_votes: max_audience_votes = votes
        
        # Calculate avg judge score for this user
        scores = await judge_score_collection.find({"competition_id": comp_id, "participant_id": user_email}).to_list(length=100)
        total_judge = 0
        if scores:
            for s in scores:
                total_judge += sum(s.get("scores", {}).values())
            total_judge = total_judge / len(scores)
            
        reg = await competition_registration_collection.find_one({"competition_id": comp_id, "user_email": user_email})
        cat = (reg.get("category") if reg else None) or sub.get("category") or comp.get("category") or "General"

        participants_data.append({
            "participant_id": user_email,
            "category": cat,
            "audience_votes": votes,
            "judge_score": total_judge
        })
        
    final_leaderboard = RankingService.calculate_leaderboard(participants_data, max_audience_votes, max_judge_score, comp)
    category_leaderboards = RankingService.calculate_category_leaderboards(final_leaderboard)
    
    # Store Snapshot
    from app.core.database import db
    result_snapshots_collection = db["result_snapshots"]
    
    snapshot_doc = {
        "competition_id": comp_id,
        "calculated_at": datetime.now(timezone.utc),
        "ranking_mode": final_leaderboard[0]["ranking_mode"] if final_leaderboard else "UNKNOWN",
        "leaderboard": final_leaderboard,
        "category_leaderboards": category_leaderboards,
        "categories": list(category_leaderboards.keys()),
        "is_approved": False,
        "is_published": False,
        "approved_by": None,
        "published_by": None
    }
    
    # Delete existing unapproved snapshot if exists
    await result_snapshots_collection.delete_many({"competition_id": comp_id, "is_approved": False})
    res = await result_snapshots_collection.insert_one(snapshot_doc)
    
    await competition_collection.update_one({"_id": ObjectId(comp_id)}, {"$set": {"result_status": "PENDING"}})
    
    return {"message": "Finalization complete. Snapshot generated for review.", "snapshot_id": str(res.inserted_id)}


@router.get("/{comp_id}/overview")
async def competition_dashboard_overview(comp_id: str, admin: dict = Depends(get_current_admin)):
    """Admin Dashboard overview for competition."""
    comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp: raise HTTPException(status_code=404, detail="Competition not found")
    
    total_participants = await competition_submission_collection.count_documents({"competition_id": comp_id, "status": {"$in": ["APPROVED", "SUBMITTED"]}})
    total_votes = await audience_vote_collection.count_documents({"competition_id": comp_id})
    total_scores = await judge_score_collection.count_documents({"competition_id": comp_id})
    
    reg_lifecycle = evaluate_competition_registration_status(comp)
    total_confirmed_regs = await competition_registration_collection.count_documents({"competition_id": comp_id, "status": "CONFIRMED"})

    return {
        "competition_id": comp_id,
        "title": comp.get("title"),
        "ranking_mode": {
            "audience_voting_enabled": comp.get("audience_voting_enabled"),
            "judge_scoring_enabled": comp.get("judge_scoring_enabled"),
        },
        "lifecycle": {
            "registration_status": reg_lifecycle["registration_status"],
            "is_registration_open": reg_lifecycle["is_registration_open"],
            "can_register": reg_lifecycle["can_register"],
            "registration_deadline": reg_lifecycle["registration_deadline"],
            "voting_status": comp.get("voting_status"),
            "judging_status": comp.get("judging_status"),
            "result_status": comp.get("result_status"),
        },
        "metrics": {
            "total_registered": total_confirmed_regs,
            "total_participants": total_participants,
            "total_audience_votes": total_votes,
            "total_judge_scores": total_scores,
        },
    }


@router.get("/{comp_id}/participants")
async def list_competition_participants(
    comp_id: str,
    status: Optional[str] = None,
    payment_status: Optional[str] = None,
    payment_method: Optional[str] = None,
    category: Optional[str] = None,
    attendance_status: Optional[str] = Query(None, description="Filter by attendance: 'PRESENT' or 'ABSENT'"),
    search: Optional[str] = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    admin: dict = Depends(get_current_admin)
):
    """
    Super Admin inspects all registered participants for a competition,
    including registration details, payment verification (Cash vs Online), file/link submissions, and attendance status.
    """
    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"$or": [{"_id": str(comp_id)}, {"id": str(comp_id)}]})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    comp_match = [str(comp_id)]
    if ObjectId.is_valid(comp_id):
        comp_match.append(ObjectId(comp_id))
    if comp.get("_id"):
        comp_match.append(comp["_id"])
        comp_match.append(str(comp["_id"]))
    comp_match = dedupe_id_variants(comp_match)

    query: Dict[str, Any] = {"competition_id": {"$in": comp_match}}
    if status and status != "ALL":
        query["status"] = status
    if payment_status and payment_status != "ALL":
        query["payment_status"] = payment_status

    if category and category.strip() and category.upper() != "ALL":
        query["category"] = category.strip()

    if attendance_status and attendance_status.strip() and attendance_status.upper() != "ALL":
        astat = attendance_status.strip().upper()
        if astat == "PRESENT":
            query["$or"] = [{"is_present": True}, {"attendance_status": "PRESENT"}]
        elif astat == "ABSENT":
            query["$or"] = [{"is_present": False}, {"is_present": {"$exists": False}}, {"attendance_status": "ABSENT"}]

    if payment_method and payment_method != "ALL":
        pm = payment_method.upper()
        if pm == "CASH":
            cash_q = [{"payment_method": "CASH"}, {"cash_payment": True}]
            if "$or" in query:
                query["$and"] = [{"$or": query.pop("$or")}, {"$or": cash_q}]
            else:
                query["$or"] = cash_q
        elif pm == "ONLINE":
            query["cash_payment"] = {"$ne": True}
            query["payment_method"] = {"$nin": ["CASH", "OFFLINE"]}
        elif pm == "FREE":
            free_q = [{"fee": 0.0}, {"fee": 0}, {"payment_status": "NOT_REQUIRED"}]
            if "$or" in query:
                query["$and"] = [{"$or": query.pop("$or")}, {"$or": free_q}]
            else:
                query["$or"] = free_q

    has_comp_regs = await competition_registration_collection.count_documents({"competition_id": {"$in": comp_match}})
    target_coll = competition_registration_collection if has_comp_regs > 0 else registration_collection

    if target_coll == registration_collection:
        query = {
            "$or": [
                {"activity_id": {"$in": comp_match}},
                {"competition_id": {"$in": comp_match}}
            ]
        }
        if status and status != "ALL":
            query["status"] = status
        if payment_status and payment_status != "ALL":
            query["payment_status"] = payment_status
        if category and category.strip() and category.upper() != "ALL":
            query["category"] = category.strip()

    if search and search.strip():
        s_val = search.strip()
        s_reg = {"$regex": re.escape(s_val), "$options": "i"}
        search_or: List[Dict[str, Any]] = [
            {"user_email": s_reg},
            {"email": s_reg},
            {"registration_reference": s_reg},
            {"user_name": s_reg},
            {"name": s_reg},
            {"full_name": s_reg},
            {"participant_name": s_reg},
            {"user_phone": s_reg},
            {"phone": s_reg},
            {"phone_number": s_reg},
            {
                "$expr": {
                    "$regexMatch": {
                        "input": {"$toString": {"$ifNull": ["$user_phone", ""]}},
                        "regex": re.escape(s_val),
                        "options": "i"
                    }
                }
            },
            {
                "$expr": {
                    "$regexMatch": {
                        "input": {"$toString": {"$ifNull": ["$phone", ""]}},
                        "regex": re.escape(s_val),
                        "options": "i"
                    }
                }
            },
            {
                "$expr": {
                    "$regexMatch": {
                        "input": {"$toString": {"$ifNull": ["$phone_number", ""]}},
                        "regex": re.escape(s_val),
                        "options": "i"
                    }
                }
            },
        ]
        if s_val.isdigit():
            try:
                num_v = int(s_val)
                search_or.extend([
                    {"user_phone": num_v},
                    {"phone": num_v},
                    {"phone_number": num_v},
                ])
            except Exception:
                pass

        user_search_or: List[Dict[str, Any]] = [
            {"email": s_reg},
            {"name": s_reg},
            {"full_name": s_reg},
            {"phone_number": s_reg},
            {"phone": s_reg},
            {
                "$expr": {
                    "$regexMatch": {
                        "input": {"$toString": {"$ifNull": ["$phone_number", ""]}},
                        "regex": re.escape(s_val),
                        "options": "i"
                    }
                }
            },
            {
                "$expr": {
                    "$regexMatch": {
                        "input": {"$toString": {"$ifNull": ["$phone", ""]}},
                        "regex": re.escape(s_val),
                        "options": "i"
                    }
                }
            },
        ]
        if s_val.isdigit():
            try:
                num_v = int(s_val)
                user_search_or.extend([
                    {"phone_number": num_v},
                    {"phone": num_v},
                ])
            except Exception:
                pass

        matched_users = await user_collection.find({"$or": user_search_or}, {"email": 1}).to_list(length=200)

        matched_emails = [u["email"] for u in matched_users if u.get("email")]
        if matched_emails:
            search_or.append({"user_email": {"$in": matched_emails}})
            search_or.append({"email": {"$in": matched_emails}})

        if "$or" in query:
            query["$and"] = [{"$or": query.pop("$or")}, {"$or": search_or}]
        else:
            query["$or"] = search_or

    sort_field = "registered_at" if target_coll == competition_registration_collection else "created_at"
    total = await target_coll.count_documents(query)
    raw_regs = await target_coll.find(query).sort(sort_field, -1).skip(skip).limit(limit).to_list(length=limit)

    emails = list({(r.get("user_email") or r.get("email") or "").strip() for r in raw_regs if (r.get("user_email") or r.get("email"))})

    users_map = {}
    if emails:
        usrs = await user_collection.find({"email": {"$in": emails}}).to_list(length=len(emails))
        users_map = {u.get("email"): u for u in usrs}

    submissions_map = {}
    if emails:
        from app.services.competition_stage_service import CompetitionStageService
        raw_sub_docs_by_email: Dict[str, dict] = {}
        subs = await competition_submission_collection.find({
            "competition_id": {"$in": comp_match},
            "user_email": {"$in": emails}
        }).to_list(length=len(emails) * 3)
        for s in subs:
            u_em = (s.get("user_email") or "").strip()
            if not u_em:
                continue
            raw_sub_docs_by_email[u_em] = CompetitionStageService._merge_best_submission(
                raw_sub_docs_by_email.get(u_em), s
            )
        for u_em, s in raw_sub_docs_by_email.items():
            s_id = str(s.get("_id"))
            media_meta = CompetitionStageService._extract_submission_media(s)
            submissions_map[u_em] = {
                "submission_id": s_id,
                "status": s.get("status", "SUBMITTED"),
                "submitted_at": s.get("submitted_at"),
                "updated_at": s.get("updated_at"),
                "files": media_meta["files"] or s.get("files", {}),
                "audio_url": media_meta["audio_url"],
                "submission_url": media_meta["submission_url"],
            }

    all_regs = await competition_registration_collection.find({"competition_id": {"$in": comp_match}}).to_list(length=5000)
    if not all_regs:
        all_regs = await registration_collection.find({
            "$or": [
                {"activity_id": {"$in": comp_match}},
                {"competition_id": {"$in": comp_match}}
            ]
        }).to_list(length=5000)
    confirmed_count = sum(1 for r in all_regs if r.get("status") == "CONFIRMED" or r.get("payment_status") in ("PAID", "NOT_REQUIRED"))
    pending_count = sum(1 for r in all_regs if r.get("status") == "PENDING" and r.get("payment_status") != "PAID")
    total_submissions = await competition_submission_collection.count_documents({"competition_id": str(comp_id)})

    online_total = 0
    online_paid = 0
    online_pending = 0
    online_fees_collected = 0.0

    cash_total = 0
    cash_collected = 0
    cash_pending = 0
    cash_fees_collected = 0.0
    cash_fees_pending = 0.0

    free_total = 0

    for r in all_regs:
        f = float(r.get("fee", 0.0))
        is_c = bool(r.get("cash_payment") or str(r.get("payment_method", "")).upper() in ["CASH", "OFFLINE"])
        p_stat = str(r.get("payment_status", "")).upper()
        c_stat = str(r.get("cash_status", "")).upper()

        if f == 0.0 or p_stat == "NOT_REQUIRED":
            free_total += 1
        elif is_c:
            cash_total += 1
            if p_stat == "PAID" or c_stat in ["PAID", "COLLECTED"]:
                cash_collected += 1
                cash_fees_collected += f
            else:
                cash_pending += 1
                cash_fees_pending += f
        else:
            online_total += 1
            if p_stat == "PAID":
                online_paid += 1
                online_fees_collected += f
            else:
                online_pending += 1

    total_fees = online_fees_collected + cash_fees_collected

    # Live stage context
    live_stage = comp.get("live_stage") or {}
    curr_stage_performer = live_stage.get("current_performer") or {}
    curr_stage_email = (curr_stage_performer.get("user_email") or "").strip().lower()

    participants_res = []
    for r in raw_regs:
        r_id = str(r["_id"])
        email = (r.get("user_email") or r.get("email") or "").strip()
        clean_email = email.lower()
        usr = users_map.get(email) or users_map.get(clean_email) or {}
        sub = submissions_map.get(email) or submissions_map.get(clean_email)

        fee_val = float(r.get("fee", 0.0))
        is_cash = bool(r.get("cash_payment") or str(r.get("payment_method", "")).upper() in ["CASH", "OFFLINE"])
        raw_p_status = str(r.get("payment_status", "PAID")).upper()
        raw_c_status = str(r.get("cash_status", "")).upper()

        if fee_val == 0.0 or raw_p_status == "NOT_REQUIRED":
            method = "FREE"
            p_status = "NOT_REQUIRED"
            c_status = ""
        elif is_cash:
            method = "CASH"
            # If cash has been collected/paid
            if raw_c_status in ["PAID", "COLLECTED"] or raw_p_status == "PAID":
                p_status = "PAID"
                c_status = "COLLECTED"
            else:
                p_status = "PENDING"
                c_status = "PENDING"
        else:
            method = "ONLINE"
            p_status = raw_p_status
            c_status = ""

        # Check stage status
        is_on_stage = bool(curr_stage_email and clean_email == curr_stage_email)
        reg_stage_status = r.get("stage_status", "NOT_STARTED")
        if is_on_stage:
            reg_stage_status = "ON_STAGE"
        elif reg_stage_status == "ON_STAGE":
            reg_stage_status = "COMPLETED"

        # Check user verification status (Admin Manual Verification)
        is_user_verified = bool(
            usr.get("is_verified")
            or usr.get("is_id_verified")
            or usr.get("is_govt_id_verified")
            or usr.get("verified_badge")
            or usr.get("verified_tick")
            or usr.get("kyc_status") == "VERIFIED"
        )

        p_name = str(usr.get("full_name") or usr.get("name") or r.get("user_name") or r.get("participant_name") or r.get("name") or "Participant")
        p_phone = str(usr.get("phone_number") or usr.get("phone") or r.get("user_phone") or r.get("phone") or "")
        p_ref = str(r.get("registration_reference") or f"CRG-{r_id[:8]}")
        p_email = str(email or "")
        p_category = str(r.get("category") or comp.get("category") or "General")

        participants_res.append({
            "_id": r_id,
            "registration_id": r_id,
            "registration_reference": p_ref,
            "competition_id": str(comp_id),
            "user_id": str(usr.get("_id")) if usr.get("_id") else str(r.get("user_id") or ""),
            "user_email": p_email,
            "email": p_email,
            "user_name": p_name,
            "name": p_name,
            "full_name": p_name,
            "user_phone": p_phone,
            "phone": p_phone,
            "phone_number": p_phone,
            "date_of_birth": str(usr.get("date_of_birth") or usr.get("dob") or r.get("date_of_birth") or ""),
            "age": usr.get("age") or r.get("age"),
            "address": str(usr.get("address") or usr.get("full_address") or r.get("address") or ""),
            "parent_phone_number": str(usr.get("parent_phone_number") or usr.get("parent_phone") or usr.get("emergency_contact") or r.get("parent_phone_number") or ""),
            "profile_photo": str(usr.get("profile_photo") or usr.get("avatar") or r.get("profile_photo") or ""),
            "avatar": str(usr.get("profile_photo") or usr.get("avatar") or r.get("profile_photo") or ""),
            "govt_id_number": str(usr.get("govt_id_number") or r.get("govt_id_number") or ""),
            "govt_id_type": str(usr.get("govt_id_type") or r.get("govt_id_type") or "AADHAAR"),
            "govt_id_url": str(usr.get("govt_id_url") or usr.get("govt_id_doc") or r.get("govt_id_url") or ""),
            "is_verified": is_user_verified,
            "is_id_verified": is_user_verified,
            "is_govt_id_verified": is_user_verified,
            "verified_badge": is_user_verified,
            "verified_tick": is_user_verified,
            "verification_status": "VERIFIED" if is_user_verified else str(usr.get("verification_status", "NOT_VERIFIED")),
            "verification_details": usr.get("verification_details"),
            "verified_at": (
                usr.get("verified_at").isoformat()
                if isinstance(usr.get("verified_at"), datetime)
                else (str(usr.get("verified_at")) if usr.get("verified_at") else None)
            ),
            "status": str(r.get("status", "CONFIRMED")),
            "payment_status": str(p_status),
            "payment_method": str(method),
            "cash_payment": is_cash,
            "cash_status": str(c_status),
            "cash_collected_at": str(r.get("cash_collected_at")) if r.get("cash_collected_at") else None,
            "cash_collected_by": str(r.get("cash_collected_by")) if r.get("cash_collected_by") else None,
            "fee": fee_val,
            "category": p_category,
            "division": p_category,
            "registered_at": r.get("registered_at"),
            "rules_accepted": bool(r.get("rules_accepted", True)),
            "submission": sub,
            "stage_status": str(reg_stage_status),
            "is_current_performer": is_on_stage,
            "stage_order": int(r.get("stage_order", 0) or 0),
            "is_present": bool(r.get("is_present", False) or r.get("attendance_status") == "PRESENT"),
            "attendance_status": str(r.get("attendance_status", "PRESENT" if r.get("is_present") else "ABSENT")),
            "attended_at": r.get("attended_at"),
            "attended_by": str(r.get("attended_by")) if r.get("attended_by") else None,
        })

    all_comp_categories = [c.get("name") for c in comp.get("categories", []) if isinstance(c, dict) and c.get("name")]
    if not all_comp_categories and comp.get("category"):
        all_comp_categories = [comp.get("category")]

    present_total = sum(1 for r in all_regs if r.get("is_present") or r.get("attendance_status") == "PRESENT")
    absent_total = max(0, len(all_regs) - present_total)

    return {
        "competition_id": str(comp_id),
        "competition_title": comp.get("title", "Competition"),
        "is_offline": bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE"),
        "venue": comp.get("venue"),
        "present_count": present_total,
        "absent_count": absent_total,
        "category": category,
        "categories": all_comp_categories,
        "total": total,
        "total_registered": len(all_regs),
        "confirmed_count": confirmed_count,
        "pending_payment_count": pending_count,
        "submissions_count": total_submissions,
        "total_fees_collected": total_fees,
        "online_total": online_total,
        "online_paid": online_paid,
        "online_pending": online_pending,
        "online_fees_collected": online_fees_collected,
        "cash_total": cash_total,
        "cash_collected": cash_collected,
        "cash_pending": cash_pending,
        "cash_fees_collected": cash_fees_collected,
        "cash_fees_pending": cash_fees_pending,
        "free_total": free_total,
        "skip": skip,
        "limit": limit,
        "live_stage": live_stage,
        "participants": participants_res
    }


@router.patch("/{comp_id}/participants/{reg_id}/confirm-cash")
async def confirm_participant_cash(
    comp_id: str,
    reg_id: str,
    admin: dict = Depends(get_current_admin)
):
    """
    Super Admin confirms receipt of cash payment at venue for a participant.
    Marks cash_status as 'COLLECTED', payment_status as 'PAID', and status as 'CONFIRMED'.
    """
    try:
        r_oid = ObjectId(reg_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid registration ID")

    reg = await competition_registration_collection.find_one({"_id": r_oid, "competition_id": str(comp_id)})
    if not reg:
        raise HTTPException(status_code=404, detail="Participant registration not found")

    now_iso = datetime.now(timezone.utc).isoformat()
    await competition_registration_collection.update_one(
        {"_id": r_oid},
        {
            "$set": {
                "cash_payment": True,
                "payment_method": "CASH",
                "cash_status": "COLLECTED",
                "payment_status": "PAID",
                "status": "CONFIRMED",
                "cash_collected_at": now_iso,
                "cash_collected_by": admin.get("email") or admin.get("name") or "admin",
                "updated_at": now_iso
            }
        }
    )
    return {
        "success": True,
        "message": "Cash payment verified and collected successfully at venue.",
        "registration_id": reg_id,
        "payment_status": "PAID",
        "cash_status": "COLLECTED",
        "cash_collected_at": now_iso
    }


@router.patch("/{comp_id}/participants/{reg_id}/revert-cash")
async def revert_participant_cash(
    comp_id: str,
    reg_id: str,
    admin: dict = Depends(get_current_admin)
):
    """Reverts cash payment status back to PENDING."""
    try:
        r_oid = ObjectId(reg_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid registration ID")

    reg = await competition_registration_collection.find_one({"_id": r_oid, "competition_id": str(comp_id)})
    if not reg:
        raise HTTPException(status_code=404, detail="Participant registration not found")

    now_iso = datetime.now(timezone.utc).isoformat()
    await competition_registration_collection.update_one(
        {"_id": r_oid},
        {
            "$set": {
                "cash_status": "PENDING",
                "payment_status": "PENDING",
                "updated_at": now_iso
            },
            "$unset": {
                "cash_collected_at": "",
                "cash_collected_by": ""
            }
        }
    )
    return {
        "success": True,
        "message": "Cash payment status reverted to PENDING.",
        "registration_id": reg_id,
        "payment_status": "PENDING",
        "cash_status": "PENDING"
    }


@router.patch("/{comp_id}/participants/{reg_id}/confirm-payment")
@router.post("/{comp_id}/participants/{reg_id}/confirm-payment")
async def confirm_participant_payment(
    comp_id: str,
    reg_id: str,
    admin: dict = Depends(get_current_admin)
):
    """
    Super Admin confirms participant payment (Online, UPI, or Cash).
    Marks payment_status as 'PAID' and registration status as 'CONFIRMED'.
    The contestant is immediately admitted into the official confirmed performance lineup.
    """
    try:
        r_oid = ObjectId(reg_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid registration ID")

    reg = await competition_registration_collection.find_one({"_id": r_oid, "competition_id": str(comp_id)})
    if not reg:
        raise HTTPException(status_code=404, detail="Participant registration not found")

    now_iso = datetime.now(timezone.utc).isoformat()
    is_cash = bool(reg.get("cash_payment") or reg.get("payment_method") == "CASH")
    update_fields: Dict[str, Any] = {
        "payment_status": "PAID",
        "status": "CONFIRMED",
        "payment_verified_at": now_iso,
        "payment_verified_by": admin.get("email") or admin.get("name") or "admin",
        "updated_at": now_iso
    }
    if is_cash:
        update_fields["cash_status"] = "COLLECTED"
        update_fields["cash_collected_at"] = now_iso
        update_fields["cash_collected_by"] = admin.get("email") or "admin"

    await competition_registration_collection.update_one(
        {"_id": r_oid},
        {"$set": update_fields}
    )
    return {
        "success": True,
        "message": "Payment verified and contestant confirmed! Admitted to the official lineup.",
        "registration_id": reg_id,
        "status": "CONFIRMED",
        "payment_status": "PAID",
        "payment_verified_at": now_iso
    }


_AUDIO_KEY_HINTS = ("audio", "music", "track", "song", "soundtrack", "beat")
_AUDIO_URL_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wma", ".amr", ".webm", ".3gp", ".caf", ".aiff")


def _is_audio_submission_entry(field_key: str, value: Any, prev_audio_url: Optional[str]) -> bool:
    if prev_audio_url and str(value).strip() == str(prev_audio_url).strip():
        return True
    val_low = str(value or "").strip().lower().split("?")[0]
    if any(val_low.endswith(ext) for ext in _AUDIO_URL_EXTS):
        return True
    key_low = str(field_key or "").strip().lower()
    if any(hint in key_low for hint in _AUDIO_KEY_HINTS):
        return True
    return False


@router.post("/{comp_id}/participants/{reg_id}/upload-music")
@router.patch("/{comp_id}/participants/{reg_id}/upload-music")
async def admin_upload_participant_music(
    comp_id: str,
    reg_id: str,
    file: UploadFile = File(...),
    field_name: Optional[str] = Form(None),
    admin: dict = Depends(get_current_admin),
):
    """
    Super Admin endpoint: Uploads or replaces an individual participant's music/audio track
    for a competition (e.g. audio received via WhatsApp after Cash/skipped upload).
    Automatically validates and transcodes WhatsApp/phone audio formats to playable MP3.
    """
    c_oid = safe_object_id(comp_id)
    comp = None
    if c_oid:
        comp = await competition_collection.find_one({"_id": c_oid})
    if not comp:
        comp = await competition_collection.find_one({"$or": [{"_id": str(comp_id)}, {"id": str(comp_id)}]})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    c_str = str(comp["_id"])
    comp_matches: List[Any] = [c_str, str(comp_id), comp.get("_id")]
    if ObjectId.is_valid(c_str):
        comp_matches.append(ObjectId(c_str))
    if ObjectId.is_valid(comp_id):
        comp_matches.append(ObjectId(comp_id))
    comp_matches = dedupe_id_variants(comp_matches)

    r_oid = safe_object_id(reg_id)
    reg_id_variants: List[Any] = dedupe_id_variants([str(reg_id).strip(), r_oid])

    reg = await competition_registration_collection.find_one({
        "_id": {"$in": reg_id_variants},
        "competition_id": {"$in": comp_matches},
    })
    is_legacy_reg = False
    if not reg:
        reg = await registration_collection.find_one({
            "_id": {"$in": reg_id_variants},
            "$or": [{"activity_id": {"$in": comp_matches}}, {"competition_id": {"$in": comp_matches}}],
        })
        is_legacy_reg = bool(reg)
    if not reg:
        # Fallback if reg_id matches a submission_id stored on a registration or submission document
        reg = await competition_registration_collection.find_one({
            "submission_id": {"$in": reg_id_variants},
            "competition_id": {"$in": comp_matches},
        })
    if not reg:
        sub_fallback = await competition_submission_collection.find_one({
            "_id": {"$in": reg_id_variants},
            "competition_id": {"$in": comp_matches},
        })
        if sub_fallback and sub_fallback.get("user_email"):
            sub_email = str(sub_fallback["user_email"]).strip()
            reg = await competition_registration_collection.find_one({
                "competition_id": {"$in": comp_matches},
                "user_email": {"$regex": f"^{re.escape(sub_email)}$", "$options": "i"},
            })
            if not reg:
                reg = {
                    "_id": sub_fallback["_id"],
                    "user_email": sub_email,
                    "user_name": sub_fallback.get("user_name"),
                    "category": sub_fallback.get("category"),
                    "date_of_birth": sub_fallback.get("date_of_birth"),
                    "age": sub_fallback.get("age"),
                    "_is_submission_fallback": True,
                }
    if not reg:
        raise HTTPException(status_code=404, detail="Participant registration not found")

    user_email = (reg.get("user_email") or reg.get("email") or "").strip()
    if not user_email:
        raise HTTPException(status_code=400, detail="Participant email is missing on registration")

    # Resolve target audio field name from competition config or default
    target_field = (field_name or "").strip()
    if not target_field:
        enriched_comp = enrich_competition_submission_config(dict(comp))
        for f in enriched_comp.get("dynamic_submission_fields") or []:
            if isinstance(f, dict) and str(f.get("type") or "").upper() == "AUDIO" and f.get("name"):
                target_field = str(f["name"]).strip()
                break
    if not target_field:
        target_field = "Audition Audio Track"

    await AudioValidator.validate_audio_file(file, target_field, allow_mp4_audio=True)
    await file.seek(0)
    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Uploaded audio file is empty.")

    cloud_url = await asyncio.to_thread(
        upload_audio,
        file_bytes,
        folder="eventora/submissions",
        filename=file.filename,
    )
    if not cloud_url:
        raise HTTPException(status_code=500, detail="Failed to upload audio file to cloud storage.")

    existing_candidates = await competition_submission_collection.find({
        "competition_id": {"$in": comp_matches},
        "user_email": {"$regex": f"^{re.escape(user_email)}$", "$options": "i"},
    }).to_list(length=20)
    existing_sub = None
    for candidate in existing_candidates:
        existing_sub = CompetitionStageService._merge_best_submission(existing_sub, candidate)

    now_utc = datetime.now(timezone.utc)
    sub_category = reg.get("category") or comp.get("category") or "General"
    sub_dob = reg.get("date_of_birth") or reg.get("dob")
    sub_age = reg.get("age")
    admin_actor = admin.get("email") or admin.get("name") or "admin"

    is_replace = False
    if existing_sub:
        prev_files = existing_sub.get("files") if isinstance(existing_sub.get("files"), dict) else {}
        prev_audio_url = existing_sub.get("audio_url")
        is_replace = bool(prev_audio_url) or any(
            _is_audio_submission_entry(k, v, prev_audio_url) for k, v in prev_files.items()
        )
        merged_files = {
            k: v
            for k, v in prev_files.items()
            if not _is_audio_submission_entry(k, v, prev_audio_url)
        }
        merged_files[target_field] = cloud_url
    else:
        merged_files = {target_field: cloud_url}

    media_meta = CompetitionStageService._extract_submission_media({"files": merged_files})
    primary_audio_url = media_meta.get("audio_url") or cloud_url
    primary_sub_url = media_meta.get("submission_url") or cloud_url

    if existing_sub:
        keep_status = existing_sub.get("status") if existing_sub.get("status") in ("APPROVED", "Scored") else SubmissionStatus.SUBMITTED.value
        await competition_submission_collection.update_one(
            {"_id": existing_sub["_id"]},
            {
                "$set": {
                    "competition_id": c_str,
                    "user_email": user_email,
                    "files": merged_files,
                    "audio_url": primary_audio_url,
                    "submission_url": primary_sub_url,
                    "media_url": primary_sub_url,
                    "category": existing_sub.get("category") or sub_category,
                    "status": keep_status,
                    "uploaded_by_admin": admin_actor,
                    "updated_at": now_utc,
                }
            },
        )
        sub_id = str(existing_sub["_id"])
    else:
        doc = {
            "competition_id": c_str,
            "user_email": user_email,
            "user_name": reg.get("user_name") or reg.get("participant_name") or reg.get("name"),
            "category": sub_category,
            "date_of_birth": sub_dob,
            "age": sub_age,
            "files": merged_files,
            "audio_url": primary_audio_url,
            "submission_url": primary_sub_url,
            "media_url": primary_sub_url,
            "status": SubmissionStatus.SUBMITTED.value,
            "uploaded_by_admin": admin_actor,
            "submitted_at": now_utc,
            "updated_at": now_utc,
        }
        res = await competition_submission_collection.insert_one(doc)
        sub_id = str(res.inserted_id)

    # Synchronize registration document & live stage performer if currently on stage
    if not reg.get("_is_submission_fallback"):
        target_reg_col = registration_collection if is_legacy_reg else competition_registration_collection
        await target_reg_col.update_one(
            {"_id": reg["_id"]},
            {
                "$set": {
                    "submission_id": sub_id,
                    "submission_url": primary_sub_url,
                    "audio_url": primary_audio_url,
                    "updated_at": now_utc,
                }
            },
        )
    try:
        live_curr = (comp.get("live_stage") or {}).get("current_performer") or {}
        if (live_curr.get("user_email") or "").strip().lower() == user_email.lower():
            await competition_collection.update_one(
                {"_id": comp["_id"]},
                {
                    "$set": {
                        "live_stage.current_performer.submission_id": sub_id,
                        "live_stage.current_performer.files": merged_files,
                        "live_stage.current_performer.media_files": media_meta.get("media_files", []),
                        "live_stage.current_performer.submission_url": primary_sub_url,
                        "live_stage.current_performer.audio_url": primary_audio_url,
                    }
                },
            )
    except Exception:
        pass

    _invalidate_comp_public_caches(c_str)
    await log_admin_action(
        admin_actor,
        "upload_participant_music",
        "competition_submission",
        sub_id,
        metadata={
            "competition_id": c_str,
            "registration_id": str(reg["_id"]),
            "participant_email": user_email,
            "is_replace": is_replace,
            "filename": file.filename,
        },
    )
    try:
        await ws_manager.broadcast_to_competition(
            c_str,
            {
                "event": "submission_updated",
                "type": "SUBMISSION_UPDATED",
                "competition_id": c_str,
                "registration_id": str(reg["_id"]),
                "submission_id": sub_id,
                "user_email": user_email,
                "audio_url": primary_audio_url,
                "submission_url": primary_sub_url,
                "timestamp": now_utc.isoformat(),
            },
        )
    except Exception:
        pass

    return {
        "success": True,
        "is_replace": is_replace,
        "message": (
            "Participant music replaced and converted for playback."
            if is_replace
            else "Participant music uploaded and converted for playback."
        ),
        "registration_id": str(reg["_id"]),
        "submission_id": sub_id,
        "field_name": target_field,
        "files": merged_files,
        "audio_url": primary_audio_url,
        "submission_url": primary_sub_url,
    }


def _strip_audio_from_doc(
    doc: Dict[str, Any],
    known_audio_urls: set[str],
) -> tuple[Dict[str, Any], Dict[str, str], set[str]]:
    """Extract and clear only audio/music fields from a submission or registration document."""
    found: set[str] = set()
    set_ops: Dict[str, Any] = {}
    unset_ops: Dict[str, str] = {}

    raw_audio = doc.get("audio_url")
    prev_audio = raw_audio.strip() if isinstance(raw_audio, str) and raw_audio.strip() else None
    if raw_audio is not None:
        if prev_audio and prev_audio.startswith("http"):
            found.add(prev_audio)
        unset_ops["audio_url"] = ""

    kept_files: Dict[str, Any] = {}
    removed_file_urls: set[str] = set()
    files = doc.get("files")
    if isinstance(files, dict):
        files_changed = False
        for k, v in files.items():
            v_str = v.strip() if isinstance(v, str) else ""
            is_known = bool(v_str and v_str in known_audio_urls)
            if is_known or _is_audio_submission_entry(str(k), v, prev_audio):
                files_changed = True
                if v_str.startswith("http"):
                    found.add(v_str)
                    removed_file_urls.add(v_str)
            else:
                kept_files[k] = v
        if files_changed:
            set_ops["files"] = kept_files

    fallback_url = next(
        (v.strip() for v in kept_files.values() if isinstance(v, str) and v.strip()),
        None,
    )
    removed_match_urls = found | removed_file_urls | known_audio_urls
    for field in ("submission_url", "media_url", "file_url"):
        val = doc.get(field)
        if not val:
            continue
        val_str = val.strip() if isinstance(val, str) else ""
        if (val_str and val_str in removed_match_urls) or _is_audio_submission_entry(field, val, prev_audio):
            if val_str.startswith("http"):
                found.add(val_str)
            if fallback_url and field in ("submission_url", "media_url"):
                set_ops[field] = fallback_url
            else:
                unset_ops[field] = ""

    return set_ops, unset_ops, found


def _strip_audio_from_stage_entry(
    entry: Dict[str, Any],
    known_audio_urls: set[str],
    collected_urls: set[str],
) -> bool:
    """Clear cached music/audio fields from a live_stage performer or lineup item."""
    changed = False
    raw_audio = entry.get("audio_url")
    prev_audio = raw_audio.strip() if isinstance(raw_audio, str) and raw_audio.strip() else None
    if raw_audio is not None:
        if prev_audio and prev_audio.startswith("http"):
            collected_urls.add(prev_audio)
        entry.pop("audio_url", None)
        changed = True

    video_link = entry.get("video_link")
    fallback_video = video_link.strip() if isinstance(video_link, str) and video_link.strip() else None
    for field in ("submission_url", "media_url"):
        val = entry.get(field)
        if not val:
            continue
        val_str = val.strip() if isinstance(val, str) else ""
        if (val_str and (val_str in known_audio_urls or val_str == prev_audio)) or _is_audio_submission_entry(
            field, val, prev_audio
        ):
            if val_str.startswith("http"):
                collected_urls.add(val_str)
            if fallback_video:
                entry[field] = fallback_video
            else:
                entry.pop(field, None)
            changed = True

    if entry.get("media_type") == "audio":
        if fallback_video:
            entry["media_type"] = "video"
        else:
            entry.pop("media_type", None)
        changed = True

    return changed


@router.delete("/{comp_id}/delete-all-music")
@router.post("/{comp_id}/delete-all-music")
async def admin_delete_all_competition_music(
    comp_id: str,
    admin: dict = Depends(get_current_admin),
):
    """
    Delete all uploaded music/audio tracks for every participant in a competition
    (database audio references and Cloudinary audio assets) while keeping all users,
    registrations, attendance, payments, scores, votes, and non-audio submissions intact.
    """
    comp, comp_id_str, comp_match = await _resolve_competition_or_404(comp_id)
    now = datetime.now(timezone.utc)
    audio_urls: set[str] = set()
    cleared_submissions = 0
    cleared_registrations = 0

    subs = await competition_submission_collection.find(
        {"competition_id": {"$in": comp_match}},
        {"_id": 1, "audio_url": 1, "files": 1, "submission_url": 1, "media_url": 1, "file_url": 1},
    ).to_list(length=5000)

    for sub in subs:
        set_ops, unset_ops, found = _strip_audio_from_doc(sub, audio_urls)
        audio_urls.update(found)
        if set_ops or unset_ops:
            set_ops["updated_at"] = now
            update_doc: Dict[str, Any] = {"$set": set_ops}
            if unset_ops:
                update_doc["$unset"] = unset_ops
            await competition_submission_collection.update_one({"_id": sub["_id"]}, update_doc)
            cleared_submissions += 1

    reg_proj = {"_id": 1, "audio_url": 1, "files": 1, "submission_url": 1, "media_url": 1, "file_url": 1}
    for reg_coll, reg_filter in (
        (competition_registration_collection, {"competition_id": {"$in": comp_match}}),
        (
            registration_collection,
            {"$or": [{"activity_id": {"$in": comp_match}}, {"competition_id": {"$in": comp_match}}]},
        ),
    ):
        regs = await reg_coll.find(reg_filter, reg_proj).to_list(length=5000)
        for reg in regs:
            set_ops, unset_ops, found = _strip_audio_from_doc(reg, audio_urls)
            audio_urls.update(found)
            if set_ops or unset_ops:
                set_ops["updated_at"] = now
                update_doc = {"$set": set_ops}
                if unset_ops:
                    update_doc["$unset"] = unset_ops
                await reg_coll.update_one({"_id": reg["_id"]}, update_doc)
                cleared_registrations += 1

    stage_changed = False
    live_stage = comp.get("live_stage")
    if isinstance(live_stage, dict):
        curr_perf = live_stage.get("current_performer")
        if isinstance(curr_perf, dict):
            if _strip_audio_from_stage_entry(curr_perf, audio_urls, audio_urls):
                stage_changed = True
        lineup = live_stage.get("lineup")
        if isinstance(lineup, list):
            for item in lineup:
                if isinstance(item, dict) and _strip_audio_from_stage_entry(item, audio_urls, audio_urls):
                    stage_changed = True
        if stage_changed:
            await competition_collection.update_one(
                {"_id": comp["_id"]},
                {"$set": {"live_stage": live_stage, "updated_at": now}},
            )

    valid_urls = sorted(u for u in audio_urls if isinstance(u, str) and u.strip().startswith("http"))
    deleted_audio_files = 0
    if valid_urls:
        results = await asyncio.gather(
            *(asyncio.to_thread(delete_cloudinary_asset_by_url, url) for url in valid_urls),
            return_exceptions=True,
        )
        deleted_audio_files = sum(1 for r in results if not isinstance(r, Exception) and bool(r))

    _invalidate_comp_public_caches(comp_id_str)
    await log_admin_action(
        admin.get("email") or "admin",
        "delete_all_competition_music",
        "competition",
        comp_id_str,
        metadata={
            "cleared_submissions": cleared_submissions,
            "cleared_registrations": cleared_registrations,
            "stage_cleared": stage_changed,
            "audio_urls_found": len(valid_urls),
            "deleted_audio_files": deleted_audio_files,
        },
    )
    await ws_manager.broadcast_to_competition(
        comp_id_str,
        {
            "event": "stage_updated",
            "competition_id": comp_id_str,
            "action": "all_music_deleted",
        },
    )

    if cleared_submissions == 0 and cleared_registrations == 0 and not stage_changed and len(valid_urls) == 0:
        msg = "No uploaded music tracks were found for this competition."
    else:
        msg = (
            f"Deleted music from {cleared_submissions} submission(s) and "
            f"{deleted_audio_files} audio file(s). All participant registrations and scores remain intact."
        )

    return {
        "success": True,
        "competition_id": comp_id_str,
        "cleared_submissions": cleared_submissions,
        "cleared_registrations": cleared_registrations,
        "stage_cleared": stage_changed,
        "audio_urls_found": len(valid_urls),
        "deleted_audio_files": deleted_audio_files,
        "message": msg,
    }


class AdminVerifyParticipantReq(BaseModel):
    notes: Optional[str] = "Manually verified by admin after physical Aadhaar check."
    govt_id_type: Optional[str] = "AADHAAR"
    govt_id_number: Optional[str] = None


@router.post("/{comp_id}/participants/{reg_id}/verify-govt-id")
@router.post("/{comp_id}/participants/{reg_id}/verify-participant")
async def verify_competition_participant_govt_id(
    comp_id: str,
    reg_id: str,
    req: Optional[AdminVerifyParticipantReq] = Body(None),
    admin: dict = Depends(get_current_admin)
):
    """
    Super Admin manually verifies a competition participant after checking their physical Aadhaar card.
    Grants the user a lifetime verified status with the official Blue Badge.
    No further verification is ever required across any competition.
    """
    clean_reg_id = reg_id.strip()
    reg = None
    if ObjectId.is_valid(clean_reg_id):
        reg = await competition_registration_collection.find_one({
            "_id": ObjectId(clean_reg_id),
            "competition_id": str(comp_id)
        })

    # If not found by registration _id, try looking up by email, reference, or user_id
    if not reg:
        reg = await competition_registration_collection.find_one({
            "competition_id": str(comp_id),
            "$or": [
                {"user_email": clean_reg_id},
                {"registration_reference": clean_reg_id},
                {"user_id": clean_reg_id}
            ]
        })

    user_email = (reg.get("user_email") if reg else clean_reg_id).strip()

    # Find the user
    user_query: Dict[str, Any] = {"is_deleted": {"$ne": True}}
    if ObjectId.is_valid(user_email):
        user_query["$or"] = [{"email": user_email}, {"_id": ObjectId(user_email)}]
    else:
        user_query["email"] = user_email

    user = await user_collection.find_one(user_query)
    if not user:
        raise HTTPException(status_code=404, detail="Participant user account not found.")

    now = datetime.now(timezone.utc)
    notes = (req.notes if (req and req.notes) else f"Manually verified at competition venue by admin {admin.get('email', 'admin')} after physical Aadhaar card check.").strip()
    id_type = (req.govt_id_type if (req and req.govt_id_type) else "AADHAAR").strip()
    id_num = req.govt_id_number.strip() if (req and req.govt_id_number) else (user.get("govt_id_number") or None)

    verification_details = {
        "verified_by": admin.get("email", "admin@upgradetalentsindia.in"),
        "verified_at": now.isoformat(),
        "method": "PHYSICAL_AADHAAR_CHECK",
        "competition_id": str(comp_id),
        "govt_id_type": id_type,
        "govt_id_number": id_num,
        "notes": notes
    }

    update_fields = {
        "is_verified": True,
        "is_id_verified": True,
        "is_govt_id_verified": True,
        "verified_badge": True,
        "verified_tick": True,
        "verification_status": "VERIFIED",
        "verified_at": now,
        "verified_by": admin.get("email", "admin@upgradetalentsindia.in"),
        "verification_details": verification_details,
        "kyc_status": "VERIFIED",
        "updated_at": now
    }
    if id_num:
        update_fields["govt_id_number"] = id_num
    if id_type:
        update_fields["govt_id_type"] = id_type

    await user_collection.update_one({"_id": user["_id"]}, {"$set": update_fields})

    # Also update competition registration document with verified flag
    try:
        await competition_registration_collection.update_many(
            {"user_email": user["email"]},
            {"$set": {
                "is_verified": True,
                "verified_badge": True,
                "verification_status": "VERIFIED",
                "updated_at": now.isoformat()
            }}
        )
    except Exception:
        pass

    # Also sync with kyc_verification_collection if present
    try:
        from app.core.database import kyc_verification_collection
        await kyc_verification_collection.update_one(
            {"user_email": user["email"]},
            {"$set": {
                "status": "VERIFIED",
                "verification_source": "ADMIN_MANUAL_VERIFICATION",
                "verified_at": now,
                "verified_by": admin.get("email", "admin@upgradetalentsindia.in"),
                "reason": notes
            }},
            upsert=True
        )
    except Exception:
        pass

    # Audit logging
    await log_admin_action(
        admin.get("email", "admin@upgradetalentsindia.in"),
        "verify_competition_participant",
        "competition_participant",
        user["email"],
        metadata={"competition_id": str(comp_id), "user_id": str(user["_id"])}
    )

    return {
        "success": True,
        "message": f"Participant {user.get('name', user['email'])} has been successfully verified with lifetime Blue Badge!",
        "user_email": user["email"],
        "is_verified": True,
        "verified_badge": True,
        "verification_status": "VERIFIED",
        "verified_at": now.isoformat()
    }


# ══════════════════════════════════════════════
# OFFLINE EVENT & COMPETITION ATTENDANCE MANAGEMENT (Admin)
# ══════════════════════════════════════════════

@router.get("/{comp_id}/attendance", response_model=CompetitionAttendanceDashboardResponse)
async def get_competition_attendance(comp_id: str, admin: dict = Depends(get_current_admin)):
    """
    Returns the complete attendance roster for an offline competition.
    Shows registered participants with their presence tick status,
    total registered, present count, absent count, and the final present lineup.
    """
    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"$or": [{"_id": str(comp_id)}, {"id": str(comp_id)}]})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    comp_match = [str(comp_id)]
    if ObjectId.is_valid(comp_id):
        comp_match.append(ObjectId(comp_id))
    if comp.get("_id"):
        comp_match.append(comp["_id"])
        comp_match.append(str(comp["_id"]))
    comp_match = dedupe_id_variants(comp_match)

    # Fetch all registrations (support up to 5000 participants)
    regs = await competition_registration_collection.find(
        {"competition_id": {"$in": comp_match}}
    ).sort([("stage_order", 1), ("registered_at", 1)]).to_list(length=5000)

    if not regs:
        regs = await registration_collection.find({
            "$or": [
                {"activity_id": {"$in": comp_match}},
                {"competition_id": {"$in": comp_match}}
            ]
        }).sort([("created_at", 1)]).to_list(length=5000)

    emails = list({(r.get("user_email") or r.get("email") or "").strip().lower() for r in regs if (r.get("user_email") or r.get("email"))})
    user_map = {}
    if emails:
        users = await user_collection.find({"email": {"$in": emails}}).to_list(length=len(emails) * 2)
        user_map = {(u.get("email") or "").strip().lower(): u for u in users}

    all_items: List[ParticipantAttendanceItem] = []
    final_present: List[ParticipantAttendanceItem] = []

    for idx, r in enumerate(regs):
        r_id = str(r["_id"])
        em = str((r.get("user_email") or r.get("email") or "").strip().lower())
        usr = user_map.get(em, {})

        name = str(
            r.get("user_name")
            or usr.get("full_name")
            or usr.get("name")
            or r.get("participant_name")
            or (em.split("@")[0].title() if em else f"Participant #{idx+1}")
        )
        phone = str(usr.get("phone_number") or usr.get("phone") or r.get("user_phone") or "")
        photo = str(usr.get("profile_photo") or usr.get("avatar") or r.get("profile_photo") or "")
        reg_ref = str(r.get("registration_reference") or f"CRG-{r_id[:8]}")
        p_cat = str(r.get("category") or comp.get("category") or "General")

        is_p = bool(r.get("is_present", False) or r.get("attendance_status") == "PRESENT")
        att_stat = str(r.get("attendance_status", "PRESENT" if is_p else "ABSENT"))

        is_user_verified = bool(
            usr.get("is_verified")
            or usr.get("is_id_verified")
            or usr.get("is_govt_id_verified")
            or usr.get("verified_badge")
            or usr.get("verified_tick")
            or usr.get("kyc_status") == "VERIFIED"
        )

        item = ParticipantAttendanceItem(
            registration_id=r_id,
            registration_reference=reg_ref,
            user_email=em,
            email=em,
            user_name=name,
            name=name,
            full_name=name,
            user_phone=phone,
            phone=phone,
            phone_number=phone,
            profile_photo=photo,
            category=p_cat,
            division=p_cat,
            stage_order=int(r.get("stage_order", idx + 1) or idx + 1),
            stage_status=str(r.get("stage_status", "NOT_STARTED")),
            is_current_performer=bool(r.get("is_current_performer")),
            is_present=is_p,
            attendance_status=att_stat,
            attended_at=r.get("attended_at"),
            attended_by=str(r.get("attended_by")) if r.get("attended_by") else None,
            is_verified=is_user_verified,
            submission_id=str(r.get("submission_id")) if r.get("submission_id") else None,
            registered_at=r.get("registered_at") or r.get("created_at")
        )
        all_items.append(item)
        if is_p:
            final_present.append(item)

    # Sort final_present chronologically by attended_at (first to give attendance is first in the list)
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

    final_present.sort(key=lambda x: (
        _parse_ts(x.attended_at),
        x.stage_order if (x.stage_order and x.stage_order > 0) else float('inf'),
        _parse_ts(x.registered_at)
    ))
    for seq_idx, p_item in enumerate(final_present, start=1):
        p_item.stage_order = seq_idx

    present_count = len(final_present)
    absent_count = len(all_items) - present_count

    return CompetitionAttendanceDashboardResponse(
        competition_id=str(comp_id),
        competition_title=comp.get("title", "Competition"),
        is_offline=bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE"),
        venue=comp.get("venue"),
        total_registered=len(all_items),
        present_count=present_count,
        absent_count=absent_count,
        final_present_list=final_present,
        all_participants=all_items,
        participants=all_items
    )


@router.patch("/{comp_id}/participants/{reg_id}/attendance")
async def update_participant_attendance(
    comp_id: str,
    reg_id: str,
    req: AttendanceUpdateReq,
    admin: dict = Depends(get_current_admin)
):
    """
    Admin toggles participant attendance (tick/untick) on competition day.
    Marks participant as PRESENT (tick) or ABSENT (untick).
    Synchronizes real-time across admin, judges, and stage queue via WebSocket.
    """
    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"$or": [{"_id": str(comp_id)}, {"id": str(comp_id)}]})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    comp_match = [str(comp_id)]
    if ObjectId.is_valid(comp_id):
        comp_match.append(ObjectId(comp_id))
    if comp.get("_id"):
        comp_match.append(comp["_id"])
        comp_match.append(str(comp["_id"]))
    comp_match = dedupe_id_variants(comp_match)

    clean_id = str(reg_id).strip()
    reg_query: Dict[str, Any] = {
        "competition_id": {"$in": comp_match},
        "$or": [
            {"registration_reference": clean_id},
            {"user_email": clean_id.lower()},
            {"user_id": clean_id}
        ]
    }
    if ObjectId.is_valid(clean_id):
        reg_query["$or"].insert(0, {"_id": ObjectId(clean_id)})
    else:
        reg_query["$or"].insert(0, {"_id": clean_id})

    reg = await competition_registration_collection.find_one(reg_query)
    is_legacy = False
    if not reg:
        legacy_query = {
            "$or": [
                {"activity_id": {"$in": comp_match}},
                {"competition_id": {"$in": comp_match}}
            ],
            "$or": reg_query["$or"]
        }
        reg = await registration_collection.find_one(legacy_query)
        is_legacy = True

    if not reg:
        raise HTTPException(status_code=404, detail="Participant registration not found.")

    is_present = bool(req.is_present)
    stat = req.attendance_status or ("PRESENT" if is_present else "ABSENT")
    now = datetime.now(timezone.utc)
    admin_email = admin.get("email", "admin@upgradetalentsindia.in")

    update_fields = {
        "is_present": is_present,
        "attendance_status": stat,
        "updated_at": now
    }
    if is_present:
        update_fields["attended_at"] = now
        update_fields["attended_by"] = admin_email
        existing_present_cnt = await competition_registration_collection.count_documents({
            "competition_id": {"$in": comp_match},
            "$or": [{"is_present": True}, {"attendance_status": "PRESENT"}],
            "_id": {"$ne": reg["_id"]}
        })
        update_fields["stage_order"] = existing_present_cnt + 1
    else:
        update_fields["attended_at"] = None
        update_fields["attended_by"] = None
        update_fields["stage_order"] = 0

    if req.notes:
        update_fields["attendance_notes"] = req.notes

    if not is_legacy:
        await competition_registration_collection.update_one(
            {"_id": reg["_id"]},
            {"$set": update_fields}
        )
    else:
        await registration_collection.update_one(
            {"_id": reg["_id"]},
            {"$set": update_fields}
        )

    # Compute updated counts for this competition (up to 5000)
    all_regs = await competition_registration_collection.find({"competition_id": {"$in": comp_match}}).to_list(length=5000)
    if not all_regs:
        all_regs = await registration_collection.find({
            "$or": [
                {"activity_id": {"$in": comp_match}},
                {"competition_id": {"$in": comp_match}}
            ]
        }).to_list(length=5000)

    present_count = sum(1 for r in all_regs if r.get("is_present") or r.get("attendance_status") == "PRESENT")
    absent_count = max(0, len(all_regs) - present_count)

    # Broadcast WebSocket update so judges, admins, and stage update simultaneously
    await ws_manager.broadcast_to_competition(str(comp_id), {
        "event": "participant_attendance_updated",
        "competition_id": str(comp_id),
        "registration_id": str(reg["_id"]),
        "user_email": reg.get("user_email") or reg.get("email"),
        "is_present": is_present,
        "attendance_status": stat,
        "present_count": present_count,
        "absent_count": absent_count,
        "timestamp": now.isoformat()
    })

    # Audit log
    await log_admin_action(
        admin_email,
        "mark_attendance" if is_present else "unmark_attendance",
        "competition_registration",
        str(reg["_id"]),
        metadata={"competition_id": str(comp_id), "status": stat, "is_present": is_present}
    )

    participant_name = reg.get("user_name") or reg.get("participant_name") or (reg.get("user_email") or "").split("@")[0].title()
    status_msg = "marked PRESENT (tick)" if is_present else "marked ABSENT (untick)"

    return {
        "success": True,
        "message": f"Participant {participant_name} {status_msg} successfully.",
        "registration_id": str(reg["_id"]),
        "is_present": is_present,
        "attendance_status": stat,
        "attended_at": now.isoformat() if is_present else None,
        "attended_by": admin_email if is_present else None,
        "present_count": present_count,
        "absent_count": absent_count
    }


@router.post("/{comp_id}/attendance/bulk")
async def bulk_update_attendance(
    comp_id: str,
    req: BulkAttendanceUpdateReq,
    admin: dict = Depends(get_current_admin)
):
    """
    Bulk marks attendance (tick/untick) for multiple registered participants.
    """
    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"$or": [{"_id": str(comp_id)}, {"id": str(comp_id)}]})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    comp_match = [str(comp_id)]
    if ObjectId.is_valid(comp_id):
        comp_match.append(ObjectId(comp_id))
    if comp.get("_id"):
        comp_match.append(comp["_id"])
        comp_match.append(str(comp["_id"]))
    comp_match = dedupe_id_variants(comp_match)

    is_present = bool(req.is_present)
    stat = req.attendance_status or ("PRESENT" if is_present else "ABSENT")
    now = datetime.now(timezone.utc)
    admin_email = admin.get("email", "admin@upgradetalentsindia.in")

    target_ids = []
    for rid in req.registration_ids:
        s_rid = str(rid).strip()
        target_ids.append(s_rid)
        if ObjectId.is_valid(s_rid):
            target_ids.append(ObjectId(s_rid))

    # Bulk update fields
    bulk_update_fields = {
        "is_present": is_present,
        "attendance_status": stat,
        "updated_at": now
    }
    if is_present:
        bulk_update_fields["attended_at"] = now
        bulk_update_fields["attended_by"] = admin_email
    else:
        bulk_update_fields["attended_at"] = None
        bulk_update_fields["attended_by"] = None
        bulk_update_fields["stage_order"] = 0

    res1 = await competition_registration_collection.update_many(
        {
            "competition_id": {"$in": comp_match},
            "$or": [
                {"_id": {"$in": target_ids}},
                {"registration_reference": {"$in": [str(x) for x in req.registration_ids]}},
                {"user_email": {"$in": [str(x).lower() for x in req.registration_ids]}}
            ]
        },
        {"$set": bulk_update_fields}
    )

    res2 = await registration_collection.update_many(
        {
            "$or": [
                {"activity_id": {"$in": comp_match}},
                {"competition_id": {"$in": comp_match}}
            ],
            "$or": [
                {"_id": {"$in": target_ids}},
                {"order_reference": {"$in": [str(x) for x in req.registration_ids]}},
                {"email": {"$in": [str(x).lower() for x in req.registration_ids]}}
            ]
        },
        {"$set": bulk_update_fields}
    )

    total_modified = res1.modified_count + res2.modified_count

    all_regs = await competition_registration_collection.find({"competition_id": {"$in": comp_match}}).to_list(length=2000)
    present_count = sum(1 for r in all_regs if r.get("is_present") or r.get("attendance_status") == "PRESENT")
    absent_count = max(0, len(all_regs) - present_count)

    await ws_manager.broadcast_to_competition(str(comp_id), {
        "event": "bulk_attendance_updated",
        "competition_id": str(comp_id),
        "is_present": is_present,
        "attendance_status": stat,
        "present_count": present_count,
        "absent_count": absent_count,
        "timestamp": now.isoformat()
    })

    return {
        "success": True,
        "message": f"Bulk attendance updated: {total_modified} participants marked {stat}.",
        "updated_count": total_modified,
        "is_present": is_present,
        "attendance_status": stat,
        "present_count": present_count,
        "absent_count": absent_count
    }


# ══════════════════════════════════════════════
# LIVE STAGE PERFORMANCE MANAGEMENT (Admin)
# ══════════════════════════════════════════════

@router.get("/{comp_id}/stage")
async def get_stage_dashboard(comp_id: str, admin: dict = Depends(get_current_admin)):
    """
    Returns live stage dashboard for this competition:
    - Active on-stage performer
    - Previous performer
    - Full list of registered participants with performance status (NOT_STARTED, ON_STAGE, COMPLETED),
      registration reference, photos, submissions, and judge scores.
    """
    return await CompetitionStageService.get_admin_stage_dashboard(comp_id)


@router.post("/{comp_id}/stage/set-performer")
async def set_stage_performer(
    comp_id: str,
    req: StagePerformerSetReq,
    admin: dict = Depends(get_current_admin)
):
    """
    Sets a registered contestant as the active on-stage performer.
    Accepts registration_id, user_email, or participant_id.
    Ensures a scorable submission exists in competition_submission_collection,
    marks previous performer as COMPLETED, and broadcasts real-time update to all judges, users, and audience.
    """
    target_id = req.identifier or req.registration_id or req.registration_reference or req.user_email or req.participant_id
    if not target_id:
        raise HTTPException(
            status_code=400,
            detail="Must provide identifier, registration_id, registration_reference, user_email, or participant_id to set performer."
        )

    return await CompetitionStageService.set_current_performer(
        comp_id=comp_id,
        identifier=target_id,
        admin_email=admin.get("email", "admin@upgradetalentsindia.in"),
        notes=req.notes
    )


@router.post("/{comp_id}/stage/next-performer")
async def advance_stage_performer(
    comp_id: str,
    admin: dict = Depends(get_current_admin)
):
    """
    Automatically advances the live stage to the next unperformed registered participant in queue.
    """
    return await CompetitionStageService.advance_to_next_performer(
        comp_id=comp_id,
        admin_email=admin.get("email", "admin@upgradetalentsindia.in")
    )


@router.post("/{comp_id}/stage/end-performance")
async def end_stage_performance(
    comp_id: str,
    admin: dict = Depends(get_current_admin)
):
    """
    Ends the current live stage performance, marks performer as COMPLETED,
    and puts stage in IDLE (intermission/waiting for next).
    """
    return await CompetitionStageService.end_current_performance(
        comp_id=comp_id,
        admin_email=admin.get("email", "admin@upgradetalentsindia.in")
    )


@router.post("/{comp_id}/stage/clear")
async def clear_stage(
    comp_id: str,
    admin: dict = Depends(get_current_admin)
):
    """Alias to clear the stage and set stage status to IDLE."""
    return await CompetitionStageService.end_current_performance(
        comp_id=comp_id,
        admin_email=admin.get("email", "admin@upgradetalentsindia.in")
    )


@router.post("/{comp_id}/stage/order")
async def update_stage_order(
    comp_id: str,
    req: StageOrderUpdateReq,
    admin: dict = Depends(get_current_admin)
):
    """Updates sequence order for registered participants for this competition."""
    return await CompetitionStageService.update_stage_orders(
        comp_id=comp_id,
        orders=req.orders
    )


# ═════════════════════════════════════════════════════════════════════════════
# Multi-Round Competition Management Endpoints
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/{comp_id}/rounds")
async def get_competition_rounds(
    comp_id: str,
    admin: dict = Depends(get_current_admin)
):
    """
    Admin API: Returns all rounds configured for a competition, with active status and qualified contestant counts.
    """
    return await CompetitionRoundService.get_rounds(comp_id)


@router.post("/{comp_id}/rounds")
async def configure_competition_rounds(
    comp_id: str,
    req: RoundsConfigureReq,
    admin: dict = Depends(get_current_admin)
):
    """
    Admin API: Configures or updates the round hierarchy for a competition.
    Example: Round 1 (100 contestants, advancing_count=10) -> Round 2 (10 finalists).
    """
    rounds_data = [r.dict() if hasattr(r, "dict") else dict(r) for r in req.rounds]
    return await CompetitionRoundService.configure_rounds(
        comp_id=comp_id,
        rounds_data=rounds_data,
        admin_email=admin.get("email", "admin@upgradetalentsindia.in")
    )


@router.post("/{comp_id}/rounds/{round_number}/set-active")
async def set_active_competition_round(
    comp_id: str,
    round_number: int,
    admin: dict = Depends(get_current_admin)
):
    """
    Admin API: Sets the specified round as currently ACTIVE.
    Automatically resets stage queue and broadcasts live updates.
    """
    return await CompetitionRoundService.set_active_round(
        comp_id=comp_id,
        round_number=round_number,
        admin_email=admin.get("email", "admin@upgradetalentsindia.in")
    )


@router.post("/{comp_id}/rounds/{round_number}/advance")
async def advance_round_contestants(
    comp_id: str,
    round_number: int,
    req: AdvanceContestantsReq,
    admin: dict = Depends(get_current_admin)
):
    """
    Admin API: Advances top N contestants (or explicitly specified contestant IDs) from round_number to next_round_number.
    Remaining participants are marked as ELIMINATED.
    """
    res = await CompetitionRoundService.advance_contestants(
        comp_id=comp_id,
        round_number=round_number,
        advancing_count=req.advancing_count,
        contestant_ids=req.contestant_ids,
        next_round_number=req.next_round_number,
        admin_email=admin.get("email", "admin@upgradetalentsindia.in"),
        notes=req.notes
    )
    # Broadcast real-time update
    try:
        from app.core.websocket import ws_manager
        await ws_manager.broadcast_to_competition(str(comp_id), {
            "event": "round_advanced",
            "type": "ROUND_ADVANCED",
            "competition_id": str(comp_id),
            "from_round": round_number,
            "to_round": req.next_round_number or (round_number + 1),
            "advanced_count": res.get("advanced_count") if isinstance(res, dict) else None,
            "timestamp": datetime.now(timezone.utc).isoformat()
        })
    except Exception:
        pass
    return res


@router.get("/{comp_id}/rounds/{round_number}/leaderboard")
async def get_round_leaderboard(
    comp_id: str,
    round_number: int,
    category: Optional[str] = Query(None),
    admin: dict = Depends(get_current_admin)
):
    """
    Admin API: Returns the independent round leaderboard showing 1st, 2nd, 3rd rankings for round_number.
    Includes score breakdowns, votes, and advancement zone indicators.
    """
    return await CompetitionRoundService.get_round_leaderboard(
        comp_id=comp_id,
        round_number=round_number,
        category=category
    )


@router.get("/{comp_id}/rounds/{round_number}/contestants")
async def get_round_contestants(
    comp_id: str,
    round_number: int,
    category: Optional[str] = Query(None),
    admin: dict = Depends(get_current_admin)
):
    """
    Admin API: Returns all contestants qualified in round_number, with their evaluation status and stage readiness.
    """
    return await CompetitionRoundService.get_round_contestants(
        comp_id=comp_id,
        round_number=round_number,
        category=category
    )


class CompetitionResetReq(BaseModel):
    clear_registrations: bool = True


async def _resolve_competition_or_404(comp_id: str) -> tuple[dict, str, list]:
    """Load competition by ObjectId or string ID and return all matching ID variants."""
    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"$or": [{"_id": str(comp_id)}, {"id": str(comp_id)}]})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")

    comp_id_str = str(comp.get("_id") or comp_id)
    raw_variants = [str(comp_id), comp_id_str]
    if ObjectId.is_valid(comp_id):
        raw_variants.append(ObjectId(comp_id))
    if comp.get("_id"):
        raw_variants.append(comp["_id"])
    comp_match = list({f"{type(x).__name__}:{x}": x for x in raw_variants}.values())
    return comp, comp_id_str, comp_match


@router.delete("/{comp_id}/participants/{reg_id}")
async def remove_competition_participant(
    comp_id: str,
    reg_id: str,
    admin: dict = Depends(get_current_admin),
):
    """
    Removes a single participant registration and all of their associated competition data
    (submissions, judge scores, draft scores, feedback, audience votes, leaderboard rows, certificates)
    and recalculates the competition participant count.
    """
    comp, comp_id_str, comp_match = await _resolve_competition_or_404(comp_id)

    reg_id_variants: list[Any] = [str(reg_id)]
    if ObjectId.is_valid(reg_id):
        reg_id_variants.append(ObjectId(reg_id))

    reg = await competition_registration_collection.find_one(
        {"_id": {"$in": reg_id_variants}, "competition_id": {"$in": comp_match}}
    )
    target_coll = competition_registration_collection
    if not reg:
        reg = await registration_collection.find_one(
            {
                "_id": {"$in": reg_id_variants},
                "$or": [{"activity_id": {"$in": comp_match}}, {"competition_id": {"$in": comp_match}}],
            }
        )
        target_coll = registration_collection
    if not reg:
        raise HTTPException(status_code=404, detail="Participant registration not found")

    email = (reg.get("user_email") or reg.get("email") or "").strip()
    email_variants = list({e for e in (email, email.lower()) if e})

    sub_query_or: list[dict] = [{"registration_id": {"$in": [str(reg_id), reg.get("_id")]}}]
    if reg.get("submission_id"):
        sub_id_raw = reg["submission_id"]
        sub_query_or.append({"_id": ObjectId(sub_id_raw) if ObjectId.is_valid(str(sub_id_raw)) else sub_id_raw})
    if email_variants:
        sub_query_or.append({"user_email": {"$in": email_variants}})
        sub_query_or.append({"email": {"$in": email_variants}})

    subs = await competition_submission_collection.find(
        {"competition_id": {"$in": comp_match}, "$or": sub_query_or},
        {"_id": 1},
    ).to_list(length=200)
    sub_ids = [str(s["_id"]) for s in subs]
    sub_oids = [s["_id"] for s in subs]

    participant_or: list[dict] = [{"registration_id": str(reg_id)}, {"participant_id": str(reg_id)}]
    if email_variants:
        participant_or.extend([
            {"participant_id": {"$in": email_variants}},
            {"user_email": {"$in": email_variants}},
            {"email": {"$in": email_variants}},
        ])
    if sub_ids:
        participant_or.extend([
            {"submission_id": {"$in": sub_ids}},
            {"participant_id": {"$in": sub_ids}},
        ])

    comp_filter = {"competition_id": {"$in": comp_match}, "$or": participant_or}
    await target_coll.delete_one({"_id": reg["_id"]})
    deleted_subs = (
        await competition_submission_collection.delete_many(
            {"competition_id": {"$in": comp_match}, "_id": {"$in": sub_oids}}
        )
        if sub_oids
        else None
    )
    if sub_ids:
        await submission_review_collection.delete_many({"submission_id": {"$in": sub_ids}})
    await judge_score_collection.delete_many(comp_filter)
    await draft_score_collection.delete_many(comp_filter)
    await judge_feedback_collection.delete_many(comp_filter)
    await coi_skip_collection.delete_many(comp_filter)
    deleted_votes = await audience_vote_collection.delete_many(comp_filter)
    deleted_lb = await leaderboard_result_collection.delete_many(comp_filter)
    if email_variants:
        await certificate_collection.delete_many(
            {"competition_id": {"$in": comp_match}, "user_email": {"$in": email_variants}}
        )

    # Clear active performer if this removed contestant was on stage
    live_stage = comp.get("live_stage") or {}
    curr_perf = live_stage.get("current_performer") or {}
    curr_perf_email = (curr_perf.get("user_email") or "").strip().lower()
    curr_perf_reg = str(curr_perf.get("registration_id") or "")
    update_fields: dict[str, Any] = {"updated_at": datetime.now(timezone.utc)}
    remaining_count = await competition_registration_collection.count_documents(
        {"competition_id": {"$in": comp_match}, "status": {"$nin": ["cancelled", "rejected", "failed"]}}
    )
    update_fields["current_participants"] = remaining_count
    if (email and curr_perf_email == email.lower()) or curr_perf_reg == str(reg_id):
        update_fields["live_stage.current_performer"] = None

    await competition_collection.update_one({"_id": comp["_id"]}, {"$set": update_fields})
    await db["result_snapshots"].delete_many({"competition_id": {"$in": comp_match}})

    await log_admin_action(
        admin.get("email") or "admin",
        "remove_competition_participant",
        "competition",
        comp_id_str,
        metadata={
            "registration_id": reg_id,
            "removed_email": email,
            "submissions_deleted": deleted_subs.deleted_count if deleted_subs else 0,
            "votes_deleted": deleted_votes.deleted_count,
            "leaderboard_deleted": deleted_lb.deleted_count,
            "remaining_participants": remaining_count,
        },
    )
    await ws_manager.broadcast_to_competition(
        comp_id_str,
        {
            "event": "leaderboard_updated",
            "competition_id": comp_id_str,
            "action": "participant_removed",
            "registration_id": reg_id,
        },
    )
    return {
        "success": True,
        "message": "Participant and all related votes/scores/leaderboard records removed.",
        "registration_id": reg_id,
        "remaining_participants": remaining_count,
        "votes_deleted": deleted_votes.deleted_count,
        "leaderboard_deleted": deleted_lb.deleted_count,
    }


@router.post("/{comp_id}/reset-data")
async def reset_competition_data(
    comp_id: str,
    req: CompetitionResetReq = Body(default=CompetitionResetReq()),
    admin: dict = Depends(get_current_admin),
):
    """
    Cleans leaderboard entries, audience votes, judge scores, draft scores, feedback, stage state,
    and optionally all participant registrations for a competition while keeping competition settings intact.
    """
    comp, comp_id_str, comp_match = await _resolve_competition_or_404(comp_id)

    comp_scope = {"competition_id": {"$in": comp_match}}
    sub_delete_filter = comp_scope if req.clear_registrations else {**comp_scope, "is_live_stage": True}
    counts = {
        "submissions": (await competition_submission_collection.delete_many(sub_delete_filter)).deleted_count,
        "submission_reviews": (await submission_review_collection.delete_many(comp_scope)).deleted_count,
        "judge_scores": (await judge_score_collection.delete_many(comp_scope)).deleted_count,
        "draft_scores": (await draft_score_collection.delete_many(comp_scope)).deleted_count,
        "judge_feedbacks": (await judge_feedback_collection.delete_many(comp_scope)).deleted_count,
        "coi_skips": (await coi_skip_collection.delete_many(comp_scope)).deleted_count,
        "audience_votes": (await audience_vote_collection.delete_many(comp_scope)).deleted_count,
        "leaderboard_results": (await leaderboard_result_collection.delete_many(comp_scope)).deleted_count,
        "judging_sessions": (await judging_session_collection.delete_many(comp_scope)).deleted_count,
        "stage_sessions": (await competition_stage_collection.delete_many(comp_scope)).deleted_count,
        "result_snapshots": (await db["result_snapshots"].delete_many(comp_scope)).deleted_count,
        "registrations": 0,
        "certificates": 0,
    }

    existing_rounds = comp.get("rounds") if isinstance(comp.get("rounds"), list) else []
    reset_rounds = []
    for idx, rd in enumerate(existing_rounds):
        r_num = int(rd.get("round_number") or (idx + 1))
        reset_rounds.append({
            **rd,
            "round_number": r_num,
            "status": "ACTIVE" if r_num == 1 else "UPCOMING",
        })

    update_set: dict[str, Any] = {
        "results_published": False,
        "results_approved": False,
        "score_visible_for_public": False,
        "scores_locked": False,
        "result_status": None,
        "live_stage": None,
        "judging_status": "pending",
        "voting_status": "CLOSED",
        "audience_voting_enabled": False,
        "current_round": 1,
        "updated_at": datetime.now(timezone.utc),
    }
    if reset_rounds:
        update_set["rounds"] = reset_rounds

    if req.clear_registrations:
        reg_deleted = (await competition_registration_collection.delete_many(comp_scope)).deleted_count
        legacy_deleted = (
            await registration_collection.delete_many(
                {"$or": [{"activity_id": {"$in": comp_match}}, {"competition_id": {"$in": comp_match}}]}
            )
        ).deleted_count
        counts["registrations"] = reg_deleted + legacy_deleted
        counts["certificates"] = (await certificate_collection.delete_many(comp_scope)).deleted_count
        update_set["current_participants"] = 0
        update_set["registered_count"] = 0
    else:
        await competition_registration_collection.update_many(
            comp_scope,
            {
                "$set": {
                    "is_present": False,
                    "attendance_status": None,
                    "attended_at": None,
                    "stage_status": None,
                    "is_on_stage": False,
                    "performed_at": None,
                    "stage_order": None,
                    "round_status": None,
                    "eliminated_round": None,
                    "round_number": None,
                },
                "$unset": {"qualified_rounds": ""},
            },
        )
        await competition_submission_collection.update_many(
            comp_scope,
            {"$set": {"status": "SUBMITTED"}},
        )
        rem_count = await competition_registration_collection.count_documents(comp_scope)
        update_set["current_participants"] = rem_count
        update_set["registered_count"] = rem_count

    await competition_collection.update_one({"_id": comp["_id"]}, {"$set": update_set})
    _invalidate_comp_public_caches(comp_id_str)

    await log_admin_action(
        admin.get("email") or "admin",
        "reset_competition_data",
        "competition",
        comp_id_str,
        metadata={"clear_registrations": req.clear_registrations, "deleted": counts},
    )
    await ws_manager.broadcast_to_competition(
        comp_id_str,
        {
            "event": "leaderboard_updated",
            "competition_id": comp_id_str,
            "action": "competition_reset",
            "clear_registrations": req.clear_registrations,
        },
    )
    return {
        "success": True,
        "message": (
            "All registrations, leaderboard entries, votes, and scores cleaned for this competition."
            if req.clear_registrations
            else "Leaderboard, votes, and judge scores cleared (registrations preserved)."
        ),
        "deleted": counts,
    }



