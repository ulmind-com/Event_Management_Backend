from fastapi import APIRouter, Query, HTTPException
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Dict, Any
import re
import uuid
from pydantic import BaseModel, Field
from bson import ObjectId
from app.core.cache import FastCache
from app.core.database import (
    user_collection,
    event_collection,
    ticket_collection,
    competition_collection,
    course_collection,
    merchandise_collection,
    booking_collection,
    issued_ticket_collection,
    seat_hold_collection,
)
from app.services.ticket import TicketService
from app.services.competition_lifecycle import (
    evaluate_competition_registration_status,
    evaluate_submission_publish_eligibility,
    evaluate_voting_window,
)
from app.services.competition_submission_config import enrich_competition_submission_config
from app.services.share_service import ShareService
from app.schemas.cms import enrich_event_fields
from app.schemas.share import ShareLinkResponse

router = APIRouter()

def clean_ids(docs):
    for doc in docs:
        doc["_id"] = str(doc["_id"])
    return docs

@router.get("/events")
async def get_events(
    skip: int = 0,
    limit: int = 50,
    search: Optional[str] = None,
    category: Optional[str] = None
):
    async def _f():
        query = {"is_deleted": {"$ne": True}}
        if search:
            query["title"] = {"$regex": search, "$options": "i"}
        if category and category.strip() and category.upper() != "ALL":
            c_clean = category.strip()
            cat_regex = {"$regex": f"^{re.escape(c_clean)}$", "$options": "i"}
            query["$or"] = [
                {"category": cat_regex},
                {"categories.name": cat_regex}
            ]
        events = await event_collection.find(query).sort([("display_order", 1), ("updated_at", -1), ("created_at", -1)]).skip(skip).limit(limit).to_list(length=limit)
        for ev in events:
            ShareService.enrich_event(ev)
            enrich_event_fields(ev)
        return clean_ids(events)

    ck = f"act_events_{skip}_{limit}_{search or ''}_{category or ''}"
    return await FastCache.cached_or_fetch(ck, 20, _f)

@router.get("/events/by-category")
async def get_events_by_category(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    """Public API: returns published events grouped by category with pagination and caching."""
    async def _f():
        events = await event_collection.find({"is_published": True, "is_deleted": {"$ne": True}}).sort([("display_order", 1), ("updated_at", -1), ("created_at", -1)]).skip(skip).limit(limit).to_list(length=limit)
        by_category = {}
        for ev in events:
            ShareService.enrich_event(ev)
            enrich_event_fields(ev)
            cats = [cat.get("name") for cat in ev.get("categories", []) if isinstance(cat, dict) and cat.get("name")]
            if not cats and ev.get("category"):
                cats = [ev["category"]]
            if not cats:
                cats = ["General"]

            cleaned = clean_ids([ev])[0]
            for cat_name in cats:
                if cat_name not in by_category:
                    by_category[cat_name] = []
                by_category[cat_name].append(cleaned)

        return {
            "categories": list(by_category.keys()),
            "by_category": by_category,
            "grouped": [{"category": k, "count": len(v), "events": v} for k, v in by_category.items()],
            "skip": skip,
            "limit": limit,
        }
    return await FastCache.cached_or_fetch(f"act_events_bycat_{skip}_{limit}", 20, _f)

@router.get("/events/{event_id}/share", response_model=ShareLinkResponse)
async def get_event_share_links(event_id: str):
    """
    Public API: returns shareable deep-link, direct ticket booking link,
    pre-composed share text, and social share links (WhatsApp, Facebook, Twitter, LinkedIn, Telegram).
    """
    ev = None
    if ObjectId.is_valid(event_id):
        ev = await event_collection.find_one({"_id": ObjectId(event_id), "is_deleted": {"$ne": True}})
    if not ev:
        ev = await event_collection.find_one({"_id": event_id, "is_deleted": {"$ne": True}})
    if not ev:
        raise HTTPException(status_code=404, detail="Event not found")
    return ShareService.build_event_share_data(ev)

@router.get("/events/{event_id}")
async def get_event_by_id(event_id: str):
    ev = None
    if ObjectId.is_valid(event_id):
        ev = await event_collection.find_one({"_id": ObjectId(event_id), "is_deleted": {"$ne": True}})
    if not ev:
        ev = await event_collection.find_one({"_id": event_id, "is_deleted": {"$ne": True}})
    if not ev:
        raise HTTPException(status_code=404, detail="Event not found")
    ev["_id"] = str(ev["_id"])
    ShareService.enrich_event(ev)
    enrich_event_fields(ev)
    return ev

class SeatHoldRequest(BaseModel):
    seats: List[str] = Field(default_factory=list)
    hold_token: Optional[str] = None
    user_email: Optional[str] = None

class SeatReleaseRequest(BaseModel):
    hold_token: str
    seats: Optional[List[str]] = None

@router.get("/events/{event_id}/booked-seats")
async def get_event_booked_seats(event_id: str, hold_token: Optional[str] = None):
    """
    Returns the real-time set of occupied/booked/held seats for an event so
    the BookMyShow-style visual seating arena disables them for concurrent users.
    If hold_token is supplied, seats held by that caller are excluded so the caller
    can see and manage their own selected seats.
    """
    clean_eid = str(event_id).strip()
    ev_match = [clean_eid]
    if ObjectId.is_valid(clean_eid):
        ev_match.append(ObjectId(clean_eid))

    now_utc = datetime.now(timezone.utc)

    # 1. Fetch confirmed bookings or active pending bookings that have NOT expired
    bookings = await booking_collection.find({
        "event_id": {"$in": ev_match},
        "$or": [
            {"booking_status": "CONFIRMED"},
            {
                "booking_status": "PENDING",
                "$or": [
                    {"expires_at": {"$gt": now_utc}},
                    {"expires_at": {"$exists": False}, "booked_at": {"$gt": now_utc - timedelta(minutes=5)}}
                ]
            }
        ]
    }, {"seats": 1, "selected_seats": 1}).to_list(length=2000)

    booked_seats = set()
    for b in bookings:
        s_list = b.get("seats") or b.get("selected_seats") or []
        for s in s_list:
            if s:
                booked_seats.add(str(s).strip().upper())

    # 2. Check issued tickets (excluding cancelled)
    tix = await issued_ticket_collection.find({
        "event_id": {"$in": ev_match},
        "status": {"$ne": "CANCELLED"}
    }, {"seats": 1, "seat": 1, "seat_number": 1}).to_list(length=2000)
    for t in tix:
        s_list = t.get("seats") or []
        for s in s_list:
            if s:
                booked_seats.add(str(s).strip().upper())
        single_seat = t.get("seat") or t.get("seat_number")
        if single_seat:
            booked_seats.add(str(single_seat).strip().upper())

    # 3. Check active seat holds (held by other users, excluding caller's hold_token)
    hold_query: Dict[str, Any] = {
        "event_id": {"$in": ev_match},
        "expires_at": {"$gt": now_utc}
    }
    if hold_token and str(hold_token).strip():
        hold_query["hold_token"] = {"$ne": str(hold_token).strip()}

    active_holds = await seat_hold_collection.find(hold_query).to_list(length=2000)
    for h in active_holds:
        s = h.get("seat_id")
        if s:
            booked_seats.add(str(s).strip().upper())

    return {
        "event_id": clean_eid,
        "booked_seats": sorted(list(booked_seats)),
        "count": len(booked_seats)
    }

@router.get("/events/{event_id}/booked-by")
async def get_event_booked_by(event_id: str, limit: int = Query(3, ge=1, le=8)):
    """
    Social proof for an event page: how many people have a confirmed booking,
    and the most recent few by first name + profile photo only (no emails,
    surnames or contact details leave the server).
    """
    clean_eid = str(event_id).strip()
    ev_match: List[Any] = [clean_eid]
    if ObjectId.is_valid(clean_eid):
        ev_match.append(ObjectId(clean_eid))

    pipeline = [
        {"$match": {"event_id": {"$in": ev_match}, "booking_status": "CONFIRMED", "user_email": {"$nin": [None, ""]}}},
        {"$sort": {"created_at": -1}},
        {"$group": {"_id": {"$toLower": "$user_email"}, "name": {"$first": "$user_name"}, "at": {"$first": "$created_at"}}},
        {"$sort": {"at": -1}},
        {"$facet": {"total": [{"$count": "n"}], "recent": [{"$limit": limit}]}},
    ]
    res = await booking_collection.aggregate(pipeline).to_list(length=1)
    facet = res[0] if res else {}
    total = (facet.get("total") or [{}])[0].get("n", 0) if facet.get("total") else 0
    recent = facet.get("recent") or []

    emails = [r["_id"] for r in recent]
    photos: Dict[str, Optional[str]] = {}
    if emails:
        async for u in user_collection.find(
            {"email": {"$in": emails}},
            {"email": 1, "profile_photo": 1, "name": 1, "full_name": 1},
        ):
            photos[str(u.get("email", "")).lower()] = u.get("profile_photo") or None

    people = []
    for r in recent:
        full = str(r.get("name") or "").strip()
        first = full.split()[0] if full else "Someone"
        people.append({"first_name": first[:24], "avatar_url": photos.get(r["_id"])})

    return {"event_id": clean_eid, "count": int(total), "people": people}

@router.post("/events/{event_id}/hold-seats")
async def hold_event_seats(event_id: str, req: SeatHoldRequest):
    """
    BookMyShow-style temporary seat reservation.
    Holds selected seats for 5 minutes (300 seconds) to prevent double-booking.
    """
    clean_eid = str(event_id).strip()
    ev_match = [clean_eid]
    if ObjectId.is_valid(clean_eid):
        ev_match.append(ObjectId(clean_eid))

    now_utc = datetime.now(timezone.utc)
    hold_token = (req.hold_token or "").strip() or str(uuid.uuid4())
    req_seats = [str(s).strip().upper() for s in req.seats if str(s).strip()]

    # If seats list is empty, release all previous holds for this token
    if not req_seats:
        await seat_hold_collection.delete_many({
            "event_id": {"$in": ev_match},
            "hold_token": hold_token
        })
        return {
            "success": True,
            "hold_token": hold_token,
            "held_seats": [],
            "expires_in": 0
        }

    if len(req_seats) > 10:
        raise HTTPException(status_code=400, detail="Maximum 10 seats can be selected per booking.")

    # 1. Check if any requested seat is in CONFIRMED bookings or active unexpired PENDING bookings
    conflict_booking = await booking_collection.find_one({
        "event_id": {"$in": ev_match},
        "seats": {"$in": req_seats},
        "$or": [
            {"booking_status": "CONFIRMED"},
            {
                "booking_status": "PENDING",
                "$or": [
                    {"expires_at": {"$gt": now_utc}},
                    {"expires_at": {"$exists": False}, "booked_at": {"$gt": now_utc - timedelta(minutes=5)}}
                ]
            }
        ]
    })
    if conflict_booking:
        conflicted = [s for s in (conflict_booking.get("seats") or []) if s in req_seats]
        conflict_msg = f"Seat(s) {', '.join(conflicted) if conflicted else 'selected'} have already been booked."
        raise HTTPException(status_code=409, detail=conflict_msg)

    # 2. Check if any requested seat is in active issued tickets
    conflict_ticket = await issued_ticket_collection.find_one({
        "event_id": {"$in": ev_match},
        "status": {"$ne": "CANCELLED"},
        "$or": [
            {"seats": {"$in": req_seats}},
            {"seat": {"$in": req_seats}}
        ]
    })
    if conflict_ticket:
        raise HTTPException(status_code=409, detail="One or more selected seats have already been issued.")

    # 3. Check if any requested seat is currently held by ANOTHER attendee
    other_hold = await seat_hold_collection.find_one({
        "event_id": {"$in": ev_match},
        "seat_id": {"$in": req_seats},
        "hold_token": {"$ne": hold_token},
        "expires_at": {"$gt": now_utc}
    })
    if other_hold:
        raise HTTPException(
            status_code=409,
            detail=f"Seat {other_hold.get('seat_id')} is currently reserved by another attendee. Please choose another seat."
        )

    # 4. Atomic 5-minute hold (300 seconds)
    expires_at = now_utc + timedelta(seconds=300)

    # Remove any seats this hold_token previously held that are not in the new req_seats
    await seat_hold_collection.delete_many({
        "event_id": {"$in": ev_match},
        "hold_token": hold_token,
        "seat_id": {"$nin": req_seats}
    })

    # Upsert holds for all requested seats
    for seat in req_seats:
        await seat_hold_collection.update_one(
            {"event_id": clean_eid, "seat_id": seat},
            {
                "$set": {
                    "event_id": clean_eid,
                    "seat_id": seat,
                    "hold_token": hold_token,
                    "user_email": req.user_email,
                    "expires_at": expires_at,
                    "updated_at": now_utc
                },
                "$setOnInsert": {
                    "created_at": now_utc
                }
            },
            upsert=True
        )

    return {
        "success": True,
        "hold_token": hold_token,
        "held_seats": req_seats,
        "expires_in": 300,
        "expires_at": expires_at.isoformat()
    }

@router.post("/events/{event_id}/release-seats")
async def release_event_seats(event_id: str, req: SeatReleaseRequest):
    """
    Releases held seats for a given hold_token.
    """
    clean_eid = str(event_id).strip()
    ev_match = [clean_eid]
    if ObjectId.is_valid(clean_eid):
        ev_match.append(ObjectId(clean_eid))

    query: Dict[str, Any] = {
        "event_id": {"$in": ev_match},
        "hold_token": req.hold_token.strip()
    }
    if req.seats:
        query["seat_id"] = {"$in": [str(s).strip().upper() for s in req.seats]}

    res = await seat_hold_collection.delete_many(query)
    return {
        "success": True,
        "released_count": res.deleted_count
    }

@router.get("/tickets")
async def get_tickets(event_id: Optional[str] = None, skip: int = 0, limit: int = 50):
    query = {"is_visible": {"$ne": False}}
    if event_id:
        clean_eid = str(event_id).strip()
        ev_matches = [clean_eid]
        if ObjectId.is_valid(clean_eid):
            ev_matches.append(ObjectId(clean_eid))
        query["event_id"] = {"$in": ev_matches}

        # Check event configuration
        ev = None
        if ObjectId.is_valid(clean_eid):
            ev = await event_collection.find_one({"_id": ObjectId(clean_eid), "is_deleted": {"$ne": True}})
        if not ev:
            ev = await event_collection.find_one({"_id": clean_eid, "is_deleted": {"$ne": True}})

        if ev and ev.get("categories"):
            cats = ev.get("categories", [])
            active_cat_names = {c["name"].strip().lower() for c in cats if c.get("name")}
            existing_tiers = await ticket_collection.find({"event_id": {"$in": ev_matches}}).to_list(length=100)

            # Clean up or hide orphaned tiers that no longer exist in cats
            for t in existing_tiers:
                t_type = (t.get("type") or "").strip().lower()
                t_cat = (t.get("category") or "").strip().lower()
                if t_type not in active_cat_names and t_cat not in active_cat_names:
                    sold = max(0, int(t.get("total_quantity", 0)) - int(t.get("available", 0)))
                    if sold == 0:
                        await ticket_collection.delete_one({"_id": t["_id"]})
                    else:
                        await ticket_collection.update_one({"_id": t["_id"]}, {"$set": {"is_visible": False}})

            # Re-fetch active tiers for this event
            tickets = await ticket_collection.find({"event_id": {"$in": ev_matches}, "is_visible": {"$ne": False}}).to_list(length=100)

            # If any category has no ticket tier yet, provision it; if it exists, ensure price & total_quantity are synced
            existing_by_name = {t.get("type", "").strip().lower(): t for t in tickets}
            existing_by_cat = {t.get("category", "").strip().lower(): t for t in tickets if t.get("category")}

            for idx, c in enumerate(cats):
                c_name = c["name"].strip()
                c_price = float(c.get("price", 0.0))
                c_cap = int(c.get("capacity") or ev.get("capacity") or 100)
                matched = existing_by_name.get(c_name.lower()) or existing_by_cat.get(c_name.lower())
                if not matched:
                    tier_doc = {
                        "event_id": clean_eid,
                        "type": c_name,
                        "category": c_name,
                        "description": c.get("description") or "",
                        "price": c_price,
                        "total_quantity": c_cap,
                        "available": c_cap,
                        "sale_start": None,
                        "sale_end": None,
                        "is_visible": True,
                        "display_order": idx,
                        "created_at": datetime.now(timezone.utc)
                    }
                    res = await ticket_collection.insert_one(tier_doc)
                    tier_doc["_id"] = str(res.inserted_id)
                    tickets.append(tier_doc)
                else:
                    # Sync price and capacity if changed
                    sold = max(0, int(matched.get("total_quantity", c_cap)) - int(matched.get("available", c_cap)))
                    matched["price"] = c_price
                    matched["total_quantity"] = c_cap
                    matched["available"] = max(0, c_cap - sold)
                    matched["display_order"] = idx
                    matched["category"] = c_name
                    matched["type"] = c_name
                    if c.get("description"):
                        matched["description"] = c.get("description")
                    await ticket_collection.update_one(
                        {"_id": matched["_id"]},
                        {"$set": {
                            "price": c_price,
                            "total_quantity": c_cap,
                            "available": max(0, c_cap - sold),
                            "display_order": idx,
                            "type": c_name,
                            "category": c_name,
                            "updated_at": datetime.now(timezone.utc)
                        }}
                    )

            # Sort strictly according to the categories list order
            cat_order = {c["name"].strip().lower(): idx for idx, c in enumerate(cats) if c.get("name")}
            tickets.sort(key=lambda t: cat_order.get((t.get("category") or t.get("type", "")).strip().lower(), 99))

            normalized = [TicketService.normalize_ticket_data(t) for t in tickets]
            return normalized[skip:skip+limit]

    tickets = await ticket_collection.find(query).skip(skip).limit(limit).to_list(length=limit)

    # Auto-provision a default ticket tier if event exists with ticketing enabled
    if event_id and not tickets and skip == 0:
        ev = None
        if ObjectId.is_valid(event_id):
            ev = await event_collection.find_one({"_id": ObjectId(event_id), "is_deleted": {"$ne": True}})
        if not ev:
            ev = await event_collection.find_one({"_id": event_id, "is_deleted": {"$ne": True}})

        if ev and ev.get("ticket_enabled", True) and not ev.get("is_deleted", False):
            cats = ev.get("categories", [])
            registered = int(ev.get("registered_count") or 0)
            if cats:
                new_tickets = []
                for idx, c in enumerate(cats):
                    c_name = c["name"]
                    c_price = float(c.get("price", 0.0))
                    c_cap = int(c.get("capacity") or ev.get("capacity") or 100)
                    tier_doc = {
                        "event_id": str(event_id),
                        "type": c_name,
                        "category": c_name,
                        "price": c_price,
                        "total_quantity": c_cap,
                        "available": max(0, c_cap - registered),
                        "sale_start": None,
                        "sale_end": None,
                        "is_visible": True,
                        "display_order": idx,
                        "created_at": datetime.now(timezone.utc)
                    }
                    res = await ticket_collection.insert_one(tier_doc)
                    tier_doc["_id"] = str(res.inserted_id)
                    new_tickets.append(tier_doc)
                tickets = new_tickets
            else:
                cap = int(ev.get("capacity") or 100)
                price = float(ev.get("price") or 0.0)
                default_ticket = {
                    "event_id": str(event_id),
                    "type": ev.get("category") or "General Admission",
                    "category": ev.get("category") or "General",
                    "price": price,
                    "total_quantity": cap,
                    "available": max(0, cap - registered),
                    "sale_start": None,
                    "sale_end": None,
                    "is_visible": True,
                    "display_order": 0,
                    "created_at": datetime.now(timezone.utc)
                }
                res = await ticket_collection.insert_one(default_ticket)
                default_ticket["_id"] = str(res.inserted_id)
                tickets = [default_ticket]

    normalized = [TicketService.normalize_ticket_data(t) for t in tickets]
    return normalized

@router.get("/tickets/{ticket_id}")
async def get_ticket_by_id(ticket_id: str):
    try:
        t_oid = ObjectId(ticket_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid ticket ID")
    ticket = await ticket_collection.find_one({"_id": t_oid})
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    return TicketService.normalize_ticket_data(ticket)

@router.get("/competitions/by-category")
async def get_competitions_by_category(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
):
    """Public API: returns published competitions grouped by category with pagination and caching."""
    async def _f():
        comps = await competition_collection.find({"is_published": True}).sort("created_at", -1).skip(skip).limit(limit).to_list(length=limit)
        by_category = {}
        for comp in comps:
            reg_eval = evaluate_competition_registration_status(comp)
            comp["registration_status"] = reg_eval["registration_status"]
            comp["is_registration_open"] = reg_eval["is_registration_open"]
            comp["can_register"] = reg_eval["can_register"]
            comp["registration_reason"] = reg_eval["reason"]
            enrich_competition_submission_config(comp)
            ShareService.enrich_competition(comp)

            cats = [cat.get("name") for cat in comp.get("categories", []) if isinstance(cat, dict) and cat.get("name")]
            if not cats and comp.get("category"):
                cats = [comp["category"]]
            if not cats:
                cats = ["General"]

            cleaned = clean_ids([comp])[0]
            for cat_name in cats:
                if cat_name not in by_category:
                    by_category[cat_name] = []
                by_category[cat_name].append(cleaned)

        return {
            "categories": list(by_category.keys()),
            "by_category": by_category,
            "grouped": [{"category": k, "count": len(v), "competitions": v} for k, v in by_category.items()],
            "skip": skip,
            "limit": limit,
        }
    return await FastCache.cached_or_fetch(f"act_comps_bycat_{skip}_{limit}", 20, _f)

@router.get("/competitions/{comp_id}/share", response_model=ShareLinkResponse)
async def get_competition_share_links(comp_id: str):
    """
    Public API: returns shareable deep-link, direct registration link,
    pre-composed share text, and social share links (WhatsApp, Facebook, Twitter, LinkedIn, Telegram).
    """
    comp = None
    if ObjectId.is_valid(comp_id):
        comp = await competition_collection.find_one({"_id": ObjectId(comp_id), "is_deleted": {"$ne": True}})
    if not comp:
        comp = await competition_collection.find_one({"_id": comp_id, "is_deleted": {"$ne": True}})
    if not comp:
        raise HTTPException(status_code=404, detail="Competition not found")
    return ShareService.build_competition_share_data(comp)

@router.get("/competitions")
async def get_competitions(
    skip: int = 0,
    limit: int = 10,
    search: Optional[str] = None,
    category: Optional[str] = None
):
    async def _f():
        query = {}
        if search:
            query["title"] = {"$regex": search, "$options": "i"}
        if category and category.strip() and category.upper() != "ALL":
            c_clean = category.strip()
            cat_regex = {"$regex": f"^{re.escape(c_clean)}$", "$options": "i"}
            query["$or"] = [
                {"category": cat_regex},
                {"categories.name": cat_regex}
            ]
        competitions = await competition_collection.find(query).sort("created_at", -1).skip(skip).limit(limit).to_list(length=limit)
        for comp in competitions:
            reg_eval = evaluate_competition_registration_status(comp)
            comp["registration_status"] = reg_eval["registration_status"]
            comp["is_registration_open"] = reg_eval["is_registration_open"]
            comp["can_register"] = reg_eval["can_register"]
            comp["registration_reason"] = reg_eval["reason"]
            if comp.get("audience_voting_enabled") and comp.get("voting_status") != "CLOSED":
                comp["voting_status"] = "OPEN"
            from app.services.competition_round_service import is_public_leaderboard_enabled
            comp["score_visible_for_public"] = is_public_leaderboard_enabled(comp)
            enrich_competition_submission_config(comp)
            ShareService.enrich_competition(comp)
        return clean_ids(competitions)

    ck = f"act_comps_{skip}_{limit}_{search or ''}_{category or ''}"
    return await FastCache.cached_or_fetch(ck, 20, _f)

@router.get("/competitions/{comp_id}")
async def get_competition_activity(comp_id: str):
    async def _f():
        try:
            c_id = ObjectId(comp_id)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid competition ID")
        comp = await competition_collection.find_one({"_id": c_id})
        if not comp:
            raise HTTPException(status_code=404, detail="Competition not found")
        comp["_id"] = str(comp["_id"])
        reg_eval = evaluate_competition_registration_status(comp)
        comp["registration_status"] = reg_eval["registration_status"]
        comp["is_registration_open"] = reg_eval["is_registration_open"]
        comp["can_register"] = reg_eval["can_register"]
        comp["registration_reason"] = reg_eval["reason"]
        comp = enrich_competition_submission_config(comp)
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
        from app.services.competition_round_service import is_public_leaderboard_enabled
        comp["score_visible_for_public"] = is_public_leaderboard_enabled(comp)
        ShareService.enrich_competition(comp)
        return comp

    return await FastCache.cached_or_fetch(f"act_comp_{comp_id}", 15, _f)

@router.get("/courses")
async def get_courses(skip: int = 0, limit: int = 10, search: Optional[str] = None):
    query = {}
    if search:
        query["title"] = {"$regex": search, "$options": "i"}
    courses = await course_collection.find(query).skip(skip).limit(limit).to_list(length=limit)
    return clean_ids(courses)

@router.get("/merchandise")
async def get_merchandise(skip: int = 0, limit: int = 10, search: Optional[str] = None):
    query = {}
    if search:
        query["name"] = {"$regex": search, "$options": "i"}
    merch = await merchandise_collection.find(query).skip(skip).limit(limit).to_list(length=limit)
    return clean_ids(merch)
