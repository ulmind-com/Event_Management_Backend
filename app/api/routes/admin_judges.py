import re
import logging
from datetime import datetime, timezone
from typing import Any, Optional
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query
from app.core.admin_auth import get_current_admin
from app.core.database import (
    user_collection,
    judge_assignment_collection,
    competition_collection,
    draft_score_collection,
)
from app.schemas.judge import JudgeCreateReq, JudgeUpdateReq, JudgeAssignmentReq
from app.services.email import EmailService
from app.services.audit import log_admin_action
from app.core.config import settings

logger = logging.getLogger(__name__)

router = APIRouter()

_JUDGE_ROLE_QUERY = {"role": {"$regex": r"^\s*judge\s*$", "$options": "i"}, "is_deleted": {"$ne": True}}
_JUDGE_PROJECTION = {
    "password_hash": 0,
    "hashed_password": 0,
    "password": 0,
    "webauthn_credentials": 0,
    "passkeys": 0,
    "otp": 0,
}


def _sanitize_bson(value: Any) -> Any:
    """Recursively convert Mongo/BSON types into JSON-safe values."""
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {str(k): _sanitize_bson(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_bson(v) for v in value]
    if hasattr(value, "to_decimal") and callable(value.to_decimal):
        return float(value.to_decimal())
    return value


async def _publish_judge_realtime(event_name: str, payload: dict, comp_id: Optional[str] = None) -> None:
    """Best-effort realtime broadcast so open admin modals refresh judge state."""
    try:
        from app.services.realtime_service import realtime_bus
        channels = ["admin:judges", "admin:competitions"]
        if comp_id:
            channels.append(f"competition:{comp_id}")
        for ch in channels:
            await realtime_bus.publish(ch, event_name, payload)
    except Exception:
        pass

@router.post("/")
async def create_judge(req: JudgeCreateReq, bg_tasks: BackgroundTasks, admin: dict = Depends(get_current_admin)):
    """Creates a new judge and stores them in the users collection with role JUDGE, sending welcome email."""
    clean_email = req.email.strip().lower()
    existing = await user_collection.find_one({"email": {"$regex": f"^{re.escape(clean_email)}$", "$options": "i"}})
    if existing:
        raise HTTPException(status_code=409, detail="User with this email already exists.")
        
    doc = req.model_dump()
    doc["email"] = clean_email
    doc["name"] = req.full_name
    doc["full_name"] = req.full_name
    doc["role"] = "JUDGE"
    doc["status"] = "ACTIVE"
    doc["is_active"] = True
    doc["is_verified"] = True
    doc["registration_complete"] = True
    doc["created_at"] = datetime.now(timezone.utc)
    
    res = await user_collection.insert_one(doc)
    bg_tasks.add_task(EmailService.send_judge_invitation, clean_email, req.full_name)
    await _publish_judge_realtime("JUDGE_CREATED", {"email": clean_email, "judge_id": str(res.inserted_id)})
    return {
        "message": "Judge created successfully",
        "email": clean_email,
        "_id": str(res.inserted_id),
        "role": "JUDGE",
    }

@router.get("/")
async def list_judges(
    limit: int = Query(500, ge=1, le=2000),
    search: Optional[str] = Query(None),
    admin: dict = Depends(get_current_admin),
):
    """List all judges newest-first, enriched with their competition assignment count."""
    query: dict[str, Any] = dict(_JUDGE_ROLE_QUERY)
    if search and search.strip():
        rx = {"$regex": re.escape(search.strip()), "$options": "i"}
        query["$or"] = [{"full_name": rx}, {"name": rx}, {"email": rx}, {"designation": rx}]

    judges = (
        await user_collection.find(query, _JUDGE_PROJECTION)
        .sort([("created_at", -1), ("_id", -1)])
        .to_list(length=limit)
    )
    
    # Pre-fetch all judge assignments for rapid mapping
    all_assignments = await judge_assignment_collection.find().to_list(length=5000)
    assignments_by_email: dict[str, list[str]] = {}
    for a in all_assignments:
        j_email = str(a.get("judge_email", "")).strip().lower()
        c_id = str(a.get("competition_id", "")).strip()
        if j_email and c_id:
            bucket = assignments_by_email.setdefault(j_email, [])
            if c_id not in bucket:
                bucket.append(c_id)

    sanitized_judges = []
    for raw_j in judges:
        j = _sanitize_bson(raw_j)
        email_key = str(j.get("email", "")).strip().lower()
        assigned_comp_ids = assignments_by_email.get(email_key, [])
        j["email"] = email_key or str(j.get("email", "")).strip()
        j["role"] = "JUDGE"
        j["name"] = j.get("name") or j.get("full_name") or "Judge"
        j["full_name"] = j.get("full_name") or j.get("name") or "Judge"
        j["assigned_competitions"] = assigned_comp_ids
        j["assigned_count"] = len(assigned_comp_ids)
        sanitized_judges.append(j)
        
    return sanitized_judges

@router.get("/{email}/assignments")
async def get_judge_assignments(email: str, admin: dict = Depends(get_current_admin)):
    """Returns list of competition IDs assigned to a judge."""
    clean_email = email.strip()
    cursor = judge_assignment_collection.find({
        "judge_email": {"$regex": f"^{re.escape(clean_email)}$", "$options": "i"}
    })
    assignments = await cursor.to_list(length=500)
    return [str(a["competition_id"]) for a in assignments]

@router.post("/{email}/send-invitation")
async def send_invitation(email: str, bg_tasks: BackgroundTasks, admin: dict = Depends(get_current_admin)):
    """Sends a welcome/appointment email instructing the judge to log in via OTP/password."""
    clean_email = email.strip()
    judge = await user_collection.find_one({
        "email": {"$regex": f"^{re.escape(clean_email)}$", "$options": "i"},
        "role": "JUDGE"
    })
    if not judge:
        raise HTTPException(status_code=404, detail="Judge not found")
        
    judge_email = judge.get("email") or clean_email
    judge_name = judge.get("full_name") or judge.get("name") or "Judge"

    # Enumerate assigned competitions to personalize invitation
    assignments = await judge_assignment_collection.find({
        "judge_email": {"$regex": f"^{re.escape(clean_email)}$", "$options": "i"}
    }).to_list(length=50)

    comp_titles = []
    for a in assignments:
        cid = str(a.get("competition_id", "")).strip()
        comp = None
        if ObjectId.is_valid(cid):
            comp = await competition_collection.find_one({"_id": ObjectId(cid)})
        if not comp:
            comp = await competition_collection.find_one({"_id": cid})
        if not comp:
            comp = await competition_collection.find_one({"id": cid})
        if comp and (comp.get("title") or comp.get("name")):
            title = comp.get("title") or comp.get("name")
            if title not in comp_titles:
                comp_titles.append(title)

    comp_display = ", ".join(comp_titles) if comp_titles else None
    bg_tasks.add_task(EmailService.send_judge_invitation, judge_email, judge_name, comp_display)
    return {"message": "Invitation sent successfully."}

@router.post("/assignments")
async def assign_judge(req: JudgeAssignmentReq, bg_tasks: BackgroundTasks, admin: dict = Depends(get_current_admin)):
    """Assigns an active judge to a competition and immediately dispatches appointment email."""
    clean_email = req.judge_email.strip()
    clean_comp_id = req.competition_id.strip()
    
    judge = await user_collection.find_one({
        "email": {"$regex": f"^{re.escape(clean_email)}$", "$options": "i"},
        **_JUDGE_ROLE_QUERY,
    })
    if not judge:
        raise HTTPException(status_code=404, detail="Judge not found")
        
    comp_matches = [clean_comp_id]
    if ObjectId.is_valid(clean_comp_id):
        comp_matches.append(ObjectId(clean_comp_id))

    existing_assignment = await judge_assignment_collection.find_one({
        "judge_email": {"$regex": f"^{re.escape(clean_email)}$", "$options": "i"},
        "competition_id": {"$in": comp_matches}
    })
    if existing_assignment:
        raise HTTPException(status_code=409, detail="Judge is already assigned to this competition.")
        
    judge_email = str(judge.get("email") or clean_email).strip().lower()
    doc = {
        "judge_email": judge_email,
        "competition_id": clean_comp_id,
        "assigned_by": admin.get("email"),
        "assigned_at": datetime.now(timezone.utc)
    }
    
    await judge_assignment_collection.insert_one(doc)

    # Fetch competition details for personalized appointment email
    comp = None
    if ObjectId.is_valid(clean_comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(clean_comp_id)})
    if not comp:
        comp = await competition_collection.find_one({"_id": clean_comp_id})
    if not comp:
        comp = await competition_collection.find_one({"id": clean_comp_id})

    comp_name = (comp.get("title") or comp.get("name")) if comp else None
    judge_name = judge.get("full_name") or judge.get("name") or "Judge"

    # Automatically activate judge scoring and open judging status for this competition
    if comp and not comp.get("judge_scoring_enabled"):
        await competition_collection.update_one(
            {"_id": comp["_id"]},
            {"$set": {"judge_scoring_enabled": True, "judging_status": comp.get("judging_status") or "OPEN"}}
        )

    # Dispatches official appointment email immediately upon assignment
    bg_tasks.add_task(EmailService.send_judge_invitation, judge_email, judge_name, comp_name)
    await _publish_judge_realtime(
        "JUDGE_ASSIGNED",
        {"judge_email": judge_email, "competition_id": clean_comp_id},
        comp_id=clean_comp_id,
    )

    return {"message": "Judge assigned successfully", "competition": comp_name}
    
@router.delete("/assignments")
async def remove_judge_assignment(req: JudgeAssignmentReq, admin: dict = Depends(get_current_admin)):
    """Removes a judge from a competition."""
    clean_email = req.judge_email.strip()
    clean_comp_id = req.competition_id.strip()
    
    comp_matches = [clean_comp_id]
    if ObjectId.is_valid(clean_comp_id):
        comp_matches.append(ObjectId(clean_comp_id))

    res = await judge_assignment_collection.delete_many({
        "judge_email": {"$regex": f"^{re.escape(clean_email)}$", "$options": "i"},
        "competition_id": {"$in": comp_matches}
    })
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Assignment not found")
    await _publish_judge_realtime(
        "JUDGE_UNASSIGNED",
        {"judge_email": clean_email.lower(), "competition_id": clean_comp_id},
        comp_id=clean_comp_id,
    )
    return {"message": "Assignment removed successfully"}

@router.get("/{identifier}")
async def get_judge(identifier: str, admin: dict = Depends(get_current_admin)):
    """Fetch single judge profile by email or user ID."""
    clean_id = identifier.strip()
    if clean_id.lower() == "assignments":
        raise HTTPException(status_code=400, detail="Invalid judge identifier.")

    query_conditions = []
    if ObjectId.is_valid(clean_id):
        query_conditions.append({"_id": ObjectId(clean_id)})
    query_conditions.append({
        "email": {"$regex": f"^{re.escape(clean_id)}$", "$options": "i"}
    })

    judge = await user_collection.find_one(
        {"$or": query_conditions, **_JUDGE_ROLE_QUERY},
        _JUDGE_PROJECTION,
    )
    if not judge:
        raise HTTPException(status_code=404, detail="Judge not found.")

    judge = _sanitize_bson(judge)
    email_key = str(judge.get("email", "")).strip().lower()
    assignments = await judge_assignment_collection.find({
        "judge_email": {"$regex": f"^{re.escape(email_key)}$", "$options": "i"}
    }).to_list(length=500)
    assigned_comp_ids = [str(a["competition_id"]) for a in assignments if a.get("competition_id")]
    judge["assigned_competitions"] = assigned_comp_ids
    judge["assigned_count"] = len(assigned_comp_ids)
    return judge

@router.patch("/{identifier}")
@router.put("/{identifier}")
async def update_judge(
    identifier: str,
    req: JudgeUpdateReq,
    admin: dict = Depends(get_current_admin),
):
    """Update judge profile details by email or user ID."""
    clean_id = identifier.strip()
    if clean_id.lower() == "assignments":
        raise HTTPException(status_code=400, detail="Invalid judge identifier.")

    query_conditions = []
    if ObjectId.is_valid(clean_id):
        query_conditions.append({"_id": ObjectId(clean_id)})
    query_conditions.append({
        "email": {"$regex": f"^{re.escape(clean_id)}$", "$options": "i"}
    })

    judge = await user_collection.find_one({
        "$or": query_conditions,
        "role": "JUDGE"
    })
    if not judge:
        raise HTTPException(status_code=404, detail="Judge not found.")

    update_data = req.model_dump(exclude_unset=True)
    if "full_name" in update_data:
        update_data["name"] = update_data["full_name"]
    update_data["updated_at"] = datetime.now(timezone.utc)

    await user_collection.update_one(
        {"_id": judge["_id"]},
        {"$set": update_data}
    )

    updated_judge = await user_collection.find_one({"_id": judge["_id"]}, _JUDGE_PROJECTION)
    return _sanitize_bson(updated_judge)

@router.delete("/{identifier}")
async def delete_judge(
    identifier: str,
    admin: dict = Depends(get_current_admin),
):
    """
    Permanently deletes a judge account by Email or ObjectId.
    Cascades deletion of judge competition assignments and unsubmitted drafts.
    """
    clean_id = identifier.strip()
    if clean_id.lower() == "assignments":
        raise HTTPException(status_code=400, detail="Invalid judge identifier.")

    query_conditions = []
    if ObjectId.is_valid(clean_id):
        query_conditions.append({"_id": ObjectId(clean_id)})
    query_conditions.append({
        "email": {"$regex": f"^{re.escape(clean_id)}$", "$options": "i"}
    })

    judge = await user_collection.find_one({
        "$or": query_conditions,
        "role": "JUDGE"
    })
    if not judge:
        raise HTTPException(status_code=404, detail="Judge not found.")

    judge_id = str(judge["_id"])
    judge_email = str(judge.get("email") or "").strip().lower()
    judge_name = judge.get("full_name") or judge.get("name") or "Judge"

    # 1. Cascade cleanup: delete competition assignments
    assignments_res = await judge_assignment_collection.delete_many({
        "judge_email": {"$regex": f"^{re.escape(judge_email)}$", "$options": "i"}
    })

    # 2. Cascade cleanup: delete unsubmitted draft scores
    await draft_score_collection.delete_many({
        "judge_email": {"$regex": f"^{re.escape(judge_email)}$", "$options": "i"}
    })

    # 3. Delete judge record from user_collection
    del_res = await user_collection.delete_one({"_id": judge["_id"]})
    if del_res.deleted_count == 0:
        raise HTTPException(status_code=500, detail="Failed to delete judge account.")

    # 4. Audit logging
    await log_admin_action(
        actor_email=admin.get("email", "admin"),
        action="delete_judge",
        resource_type="judge",
        resource_id=judge_email,
        outcome="success",
        metadata={
            "judge_id": judge_id,
            "judge_name": judge_name,
            "unassigned_competitions": assignments_res.deleted_count,
        }
    )

    logger.info(
        f"Admin '{admin.get('email')}' deleted judge '{judge_email}' (ID: {judge_id}), "
        f"removed {assignments_res.deleted_count} assignments."
    )

    return {
        "message": f"Judge '{judge_name}' deleted successfully.",
        "judge_id": judge_id,
        "email": judge_email,
        "unassigned_competitions_count": assignments_res.deleted_count
    }
