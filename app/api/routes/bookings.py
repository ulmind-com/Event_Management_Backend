from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Header, Query
from typing import Optional, List, Dict, Any
from bson import ObjectId
from app.api.deps import get_current_user
from app.core.database import booking_collection, ticket_collection, event_collection, issued_ticket_collection, seat_hold_collection
from app.schemas.booking import BookingCreateReq, BookingResponse, BookingStatus, PaymentStatus
from app.schemas.cms import is_cash_on_venue_enabled
from app.services.payment import PaymentService
from app.services.ticket import TicketService
from app.core.idempotency import IdempotencyManager
from app.core.transactions import database_transaction
from app.core.concurrency import ResourceLockManager
from datetime import datetime, timezone, timedelta
import asyncio
import re
import uuid
import logging

logger = logging.getLogger("eventora.bookings")

router = APIRouter()

async def generate_tickets(booking_id: str, booking_ref: str, event_id: str, ticket_type: str, user_email: str, quantity: int, names: list, payment_method: str = "ONLINE", payment_status: str = "PENDING", category: Optional[str] = None, seats: Optional[list] = None):
    """Background task to generate digital admission pass once confirmed with multi-person quantity and assigned seats."""
    b_doc = None
    if booking_ref:
        b_doc = await booking_collection.find_one({"booking_reference": booking_ref})
    if not b_doc and booking_id and ObjectId.is_valid(booking_id):
        b_doc = await booking_collection.find_one({"_id": ObjectId(booking_id)})

    if b_doc:
        if not seats:
            seats = b_doc.get("seats") or []
        if not names:
            names = b_doc.get("holder_names") or []
        if not category:
            category = b_doc.get("category") or b_doc.get("ticket_type")
        if not quantity or quantity <= 1:
            quantity = int(b_doc.get("quantity") or quantity or 1)
        if not user_email:
            user_email = b_doc.get("user_email")
        if payment_method == "ONLINE" and b_doc.get("payment_method"):
            payment_method = b_doc.get("payment_method")
        if payment_status == "PENDING" and b_doc.get("payment_status"):
            payment_status = b_doc.get("payment_status")

    total_amount = b_doc.get("total_amount") if b_doc else None
    unit_price = b_doc.get("unit_price") if b_doc else None
    if unit_price is None and total_amount is not None and quantity > 0:
        unit_price = round(total_amount / quantity, 2)

    ev_doc = None
    if event_id and ObjectId.is_valid(event_id):
        ev_doc = await event_collection.find_one({"_id": ObjectId(event_id)})

    cover_img = None
    ev_title = None
    ev_date = None
    ev_time = None
    ev_venue = None
    if ev_doc:
        ev_title = ev_doc.get("title")
        ev_date = ev_doc.get("date")
        ev_time = ev_doc.get("time")
        ev_venue = ev_doc.get("venue")
        cover_img = (
            ev_doc.get("card_image_url")
            or ev_doc.get("image_url")
            or ev_doc.get("banner_url")
            or ev_doc.get("banner_image_url")
            or ev_doc.get("cover_image")
        )

    docs = []
    ticket_ref = f"TKT-{uuid.uuid4().hex[:8].upper()}"
    qr_token = TicketService.generate_qr_token(ticket_ref, booking_ref)
    holder_names_list = [n for n in (names or []) if n]
    primary_name = holder_names_list[0] if holder_names_list else "Attendee"
    holder_display = primary_name + (f" (+{quantity - 1} Guests)" if quantity > 1 else "")
    cat_val = category or ticket_type or "General"
    seats_list = [str(s).strip() for s in (seats or []) if s]
    primary_seat = seats_list[0] if seats_list else None
    
    docs.append({
        "ticket_ref": ticket_ref,
        "booking_id": booking_id,
        "booking_ref": booking_ref,
        "event_id": event_id,
        "event_title": ev_title,
        "event_date": ev_date,
        "event_time": ev_time,
        "event_venue": ev_venue,
        "event_cover": cover_img,
        "event_image": cover_img,
        "category": cat_val,
        "ticket_type": ticket_type,
        "holder_email": user_email,
        "holder_name": holder_display,
        "holder_names": holder_names_list if holder_names_list else [primary_name],
        "quantity": quantity,
        "seats": seats_list,
        "seat": primary_seat,
        "admitted_count": 0,
        "is_checked_in": False,
        "check_in_time": None,
        "status": "ACTIVE",
        "qr_token": qr_token,
        "unit_price": unit_price,
        "total_amount": total_amount,
        "total_booking_amount": total_amount,
        "total_price": total_amount,
        "price": total_amount if (total_amount is not None and quantity > 1) else (unit_price or total_amount),
        "payment_method": payment_method,
        "payment_status": payment_status,
        "is_cash": (payment_method == "CASH"),
        "cash_payment": (payment_method == "CASH"),
        "cash_status": "PENDING" if payment_method == "CASH" else None,
        "cash_collected": False,
        "cash_collect_done": False,
        "is_cash_pending": (payment_method == "CASH"),
        "issued_at": datetime.now(timezone.utc)
    })
    if docs:
        await issued_ticket_collection.insert_many(docs)

        # Authoritative trigger: TICKET_CONFIRMATION
        try:
            from app.services.notification_service import NotificationService
            from app.core.notification_types import NotificationType, NotificationPriority, SoundCategory
            from app.schemas.notification import NotificationCreate

            await NotificationService.create_notification(NotificationCreate(
                recipient_user_id=user_email,
                notification_type=NotificationType.TICKET_CONFIRMATION,
                title="Tickets Confirmed",
                message=f"Your {quantity} ticket(s) for booking {booking_ref} have been successfully issued.",
                resource_type="booking",
                resource_id=booking_id,
                action_url=f"/bookings/{booking_id}",
                priority=NotificationPriority.HIGH,
                sound_category=SoundCategory.TICKET,
                deduplication_key=f"ticket_conf_{booking_id}",
                source_module="bookings",
                source_event_id=booking_ref,
            ))
        except Exception as e:
            pass

        # Send Ultra-Premium Ticket Confirmation Email with Real Scannable QR & Event Details
        try:
            from app.services.email import EmailService
            ev_schedule = f"{ev_date} • {ev_time}" if (ev_date and ev_time) else (ev_date or ev_time or "")
            EmailService.send_ticket_confirmation(
                email=user_email,
                name=primary_name,
                event_title=ev_title or "Official Live Event",
                ticket_reference=ticket_ref,
                booking_reference=booking_ref,
                event_date=ev_schedule,
                venue=ev_venue,
                quantity=quantity,
                category=cat_val,
                seats=seats_list,
                holder_names=holder_names_list,
                total_amount=total_amount,
                unit_price=unit_price,
                payment_method=payment_method,
                payment_status=payment_status,
                event_cover=cover_img,
                qr_token=qr_token,
                event_id=str(event_id) if event_id else None
            )
        except Exception as e:
            logger.error(f"Failed to dispatch ticket confirmation email for {ticket_ref}: {e}", exc_info=True)

        # Schedule Event Reminders
        try:
            from app.services.notification_scheduler import NotificationSchedulerService
            ev = await event_collection.find_one({"_id": ObjectId(event_id)}) if ObjectId.is_valid(event_id) else None
            if ev and ev.get("start_date"):
                st = ev.get("start_date")
                if isinstance(st, str):
                    st = datetime.fromisoformat(st)
                await NotificationSchedulerService.schedule_event_reminders(
                    event_id=str(event_id),
                    event_title=ev.get("title", "Event"),
                    start_time=st
                )
        except Exception as e:
            pass

def check_event_deadline(event: dict) -> None:
    """Enforces registration deadline and event conclusion for bookings."""
    ist = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(ist)

    # 1. Check explicit registration deadline
    deadline = event.get("registration_deadline")
    if deadline:
        try:
            if isinstance(deadline, str):
                dl_str = deadline.strip()
                if len(dl_str) == 10 and dl_str.count("-") == 2:
                    y, m, d = [int(x) for x in dl_str.split("-")]
                    dl_dt = datetime(y, m, d, 23, 59, 59, 999999, tzinfo=ist)
                else:
                    dl_dt = datetime.fromisoformat(dl_str)
                    if dl_dt.tzinfo is None:
                        dl_dt = dl_dt.replace(tzinfo=ist)
            elif isinstance(deadline, datetime):
                dl_dt = deadline if deadline.tzinfo else deadline.replace(tzinfo=ist)
            else:
                dl_dt = None

            if dl_dt and now_ist > dl_dt:
                raise HTTPException(
                    status_code=400,
                    detail=f"Registration deadline ({deadline}) has passed for this event. Ticket booking is closed."
                )
        except HTTPException:
            raise
        except Exception:
            pass

    # 2. Check event date & time
    ev_date = event.get("date")
    if ev_date:
        try:
            if isinstance(ev_date, str):
                date_str = ev_date.strip()
                if len(date_str) == 10 and date_str.count("-") == 2:
                    y, m, d = [int(x) for x in date_str.split("-")]
                    ev_time = event.get("time")
                    h, minute = 23, 59
                    if ev_time and isinstance(ev_time, str):
                        m_time = re.search(r'(\d{1,2}):(\d{2})(?:\s*([aApP][mM]))?', ev_time)
                        if m_time:
                            th = int(m_time.group(1))
                            tm = int(m_time.group(2))
                            mer = m_time.group(3)
                            if mer:
                                if mer.upper() == "PM" and th < 12:
                                    th += 12
                                elif mer.upper() == "AM" and th == 12:
                                    th = 0
                            h, minute = th, tm
                    ev_dt = datetime(y, m, d, h, minute, 0, tzinfo=ist)
                else:
                    ev_dt = datetime.fromisoformat(date_str)
                    if ev_dt.tzinfo is None:
                        ev_dt = ev_dt.replace(tzinfo=ist)
            elif isinstance(ev_date, datetime):
                ev_dt = ev_date if ev_date.tzinfo else ev_date.replace(tzinfo=ist)
            else:
                ev_dt = None

            if ev_dt and now_ist > ev_dt:
                raise HTTPException(
                    status_code=400,
                    detail=f"This event concluded on {ev_date}. Ticket booking is closed."
                )
        except HTTPException:
            raise
        except Exception:
            pass

@router.post("/", response_model=dict)
async def create_booking(
    req: BookingCreateReq,
    bg_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(None, alias="X-Idempotency-Key")
):
    clean_idem_key = idempotency_key or x_idempotency_key
    user_email = current_user.get("email")

    # 1. Acquire Idempotency Lock or Replay Cached Result
    idem = await IdempotencyManager.acquire_or_replay(
        key=clean_idem_key,
        payload=req,
        user_email=user_email,
        endpoint="/api/bookings"
    )
    if idem.is_replay:
        return idem.replay_response()

    try:
        try:
            e_id = ObjectId(req.event_id)
        except:
            raise HTTPException(status_code=400, detail="Invalid event ID")

        event = await event_collection.find_one({"_id": e_id, "is_published": True})
        if not event:
            raise HTTPException(status_code=404, detail="Event not found or not published")
        if not event.get("registration_enabled", True) or not event.get("ticket_enabled", True):
            raise HTTPException(status_code=400, detail="Ticketing is closed for this event")
        if event.get("event_status") in ["completed", "cancelled"]:
            raise HTTPException(status_code=400, detail=f"This event is {event.get('event_status')}. Ticket booking is closed.")

        check_event_deadline(event)

        raw_items = []
        if req.items:
            raw_items = [it.model_dump() for it in req.items if it.quantity > 0]
        elif req.categories and len(req.categories) > 1:
            raw_items = [{"category": c, "quantity": 1} for c in req.categories]
        else:
            qty = req.quantity if req.quantity is not None else 1
            raw_items = [{
                "ticket_id": req.ticket_id,
                "category": req.category,
                "quantity": qty,
                "holder_names": req.holder_names or []
            }]

        if not raw_items:
            raise HTTPException(status_code=400, detail="Please select at least one ticket category")

        booked_items = []
        total_amount = 0.0
        total_quantity = 0

        # Pre-resolve ticket tiers
        resolved_items = []
        for it in raw_items:
            it_qty = it.get("quantity", 1)
            it_ticket_id = it.get("ticket_id")
            it_category = (it.get("category") or "").strip()

            item_ticket = None
            item_tid = None

            if it_ticket_id and ObjectId.is_valid(it_ticket_id):
                item_tid = ObjectId(it_ticket_id)
                item_ticket = await ticket_collection.find_one({"_id": item_tid, "event_id": str(e_id)})

            if not item_ticket and it_category:
                cat_regex = {"$regex": f"^{re.escape(it_category)}$", "$options": "i"}
                item_ticket = await ticket_collection.find_one({
                    "event_id": str(e_id),
                    "$or": [{"category": cat_regex}, {"type": cat_regex}, {"categories": cat_regex}]
                })
                if item_ticket:
                    item_tid = item_ticket["_id"]

            if not item_ticket and it_category:
                match_cat = next((c for c in event.get("categories", []) if c.get("name", "").strip().lower() == it_category.lower()), None)
                if match_cat:
                    c_price = float(match_cat.get("price", 0.0))
                    c_cap = int(match_cat.get("capacity") or event.get("capacity") or 100)
                    new_tier = {
                        "event_id": str(e_id),
                        "type": match_cat["name"],
                        "category": match_cat["name"],
                        "categories": [match_cat["name"]],
                        "price": c_price,
                        "total_quantity": c_cap,
                        "available": c_cap,
                        "sale_start": None,
                        "sale_end": None,
                        "is_visible": True,
                        "display_order": 0,
                        "created_at": datetime.now(timezone.utc)
                    }
                    res_tier = await ticket_collection.insert_one(new_tier)
                    item_ticket = new_tier
                    item_tid = res_tier.inserted_id

            if not item_ticket:
                avail_tickets = await ticket_collection.find({"event_id": str(e_id)}).to_list(length=10)
                if len(avail_tickets) == 1:
                    item_ticket = avail_tickets[0]
                    item_tid = item_ticket["_id"]
                elif not it_ticket_id and not it_category:
                    raise HTTPException(status_code=400, detail="Please select a ticket tier or category")
                else:
                    raise HTTPException(status_code=404, detail=f"Ticket tier not found for category '{it_category}'")

            final_cat = it_category or item_ticket.get("category") or item_ticket.get("type") or "General"
            
            # Authoritative dynamic price from event.categories takes absolute precedence
            cat_match = next((c for c in event.get("categories", []) if isinstance(c, dict) and (c.get("name") or "").strip().lower() == final_cat.strip().lower()), None)
            if cat_match and cat_match.get("price") is not None:
                unit_p = float(cat_match["price"])
                # Auto-sync stale ticket_collection tier price
                if item_ticket and float(item_ticket.get("price", 0.0)) != unit_p and item_ticket.get("_id"):
                    await ticket_collection.update_one(
                        {"_id": item_ticket["_id"]},
                        {"$set": {"price": unit_p, "updated_at": datetime.now(timezone.utc)}}
                    )
            elif item_ticket and item_ticket.get("price") is not None:
                unit_p = float(item_ticket.get("price", 0.0))
            else:
                unit_p = float(event.get("price") or 0.0)

            subtotal = unit_p * it_qty
            total_amount += subtotal
            total_quantity += it_qty

            resolved_items.append({
                "item_tid": item_tid,
                "it_qty": it_qty,
                "final_cat": final_cat,
                "unit_p": unit_p,
                "subtotal": subtotal,
                "ticket_type": item_ticket.get("type") or final_cat,
                "holder_names": it.get("holder_names") or []
            })

            booked_items.append({
                "ticket_id": str(item_tid),
                "category": final_cat,
                "ticket_type": item_ticket.get("type") or final_cat,
                "quantity": it_qty,
                "unit_price": unit_p,
                "subtotal": subtotal,
                "holder_names": it.get("holder_names") or []
            })

        distinct_categories = list(dict.fromkeys([b_it["category"] for b_it in booked_items]))
        primary_category = distinct_categories[0] if len(distinct_categories) == 1 else ", ".join(distinct_categories)
        first_tid = booked_items[0]["ticket_id"]
        unit_price = booked_items[0]["unit_price"] if len(booked_items) == 1 else (total_amount / max(1, total_quantity))

        booking_ref = f"BKG-{uuid.uuid4().hex[:10].upper()}"
        now_utc = datetime.now(timezone.utc)
        expires_at = now_utc + timedelta(minutes=5)

        payment_method = (getattr(req, "payment_method", None) or "ONLINE").strip().upper()
        if payment_method not in ["ONLINE", "CASH", "OFFLINE"]:
            payment_method = "ONLINE"
        if payment_method in ["CASH", "OFFLINE"] and total_amount > 0.0 and not is_cash_on_venue_enabled(event):
            raise HTTPException(
                status_code=400,
                detail="Cash on Venue payment is disabled for this event. Please pay online."
            )

        requested_seats = [str(s).strip().upper() for s in (getattr(req, "seats", None) or []) if str(s).strip()]
        if requested_seats:
            # Check for conflict with other confirmed bookings or unexpired pending bookings
            booked_seat_conflict = await booking_collection.find_one({
                "event_id": str(e_id),
                "seats": {"$in": requested_seats},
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
            if booked_seat_conflict:
                conflicted = [s for s in (booked_seat_conflict.get("seats") or []) if s in requested_seats]
                raise HTTPException(
                    status_code=409,
                    detail=f"Seat(s) {', '.join(conflicted) if conflicted else 'selected'} are already booked."
                )

            # Check if held by another user in seat_holds
            other_hold = await seat_hold_collection.find_one({
                "event_id": str(e_id),
                "seat_id": {"$in": requested_seats},
                "user_email": {"$ne": user_email},
                "expires_at": {"$gt": now_utc}
            })
            if other_hold and other_hold.get("user_email"):
                raise HTTPException(
                    status_code=409,
                    detail=f"Seat {other_hold.get('seat_id')} is currently reserved by another attendee."
                )

        booking = {
            "booking_reference": booking_ref,
            "event_id": str(e_id),
            "ticket_id": first_tid,
            "category": primary_category,
            "categories": distinct_categories,
            "items": booked_items,
            "ticket_type": booked_items[0]["ticket_type"],
            "user_email": current_user["email"],
            "user_name": current_user.get("name") or current_user.get("full_name") or "Attendee",
            "user_phone": current_user.get("phone_number") or current_user.get("phone") or "",
            "holder_names": req.holder_names or [],
            "seats": requested_seats,
            "quantity": total_quantity,
            "unit_price": unit_price,
            "total_amount": total_amount,
            "booked_at": now_utc,
            "expires_at": expires_at,
            "payment_method": payment_method,
            "payment_reference": None
        }

        # ── Execute Multi-Document ACID Transaction for Inventory & Booking Creation ──
        ticket_lock_keys = [f"ticket:{res_it['item_tid']}" for res_it in resolved_items if res_it.get("item_tid")]
        async with ResourceLockManager.acquire_many(ticket_lock_keys):
            async with database_transaction() as session:
                # 1. Atomic conditional stock decrement for all ticket tiers
                for res_it in resolved_items:
                    up_res = await ticket_collection.update_one(
                        {"_id": res_it["item_tid"], "event_id": str(e_id), "available": {"$gte": res_it["it_qty"]}},
                        {"$inc": {"available": -res_it["it_qty"]}},
                        session=session
                    )
                    if up_res.modified_count == 0:
                        raise HTTPException(
                            status_code=409,
                            detail=f"Insufficient tickets available for category '{res_it['final_cat']}'."
                        )

                # 2. Insert Booking Record
                if total_amount == 0.0:
                    booking["booking_status"] = BookingStatus.CONFIRMED.value
                    booking["payment_status"] = PaymentStatus.NOT_REQUIRED.value
                    booking["payment_status_display"] = "SUCCESS"
                    booking["confirmed_at"] = now_utc
                elif payment_method in ["CASH", "OFFLINE"]:
                    booking["booking_status"] = BookingStatus.CONFIRMED.value
                    booking["payment_status"] = PaymentStatus.PENDING.value
                    booking["payment_status_display"] = "PENDING"
                    booking["payment_method"] = "CASH"
                    booking["cash_payment"] = True
                    booking["cash_status"] = "PENDING"
                    booking["confirmed_at"] = now_utc
                else:
                    booking["booking_status"] = BookingStatus.PENDING.value
                    booking["payment_status"] = PaymentStatus.PENDING.value
                    booking["payment_status_display"] = "PENDING"
                    booking["payment_method"] = "ONLINE"

                ins_res = await booking_collection.insert_one(booking, session=session)
                booking_oid = ins_res.inserted_id

                # 3. If Free or Cash, increment event registered_count in same transaction
                if total_amount == 0.0 or payment_method in ["CASH", "OFFLINE"]:
                    await event_collection.update_one(
                        {"_id": e_id},
                        {"$inc": {"registered_count": total_quantity}},
                        session=session
                    )

        # ── Post-Commit Operations ──
        if requested_seats:
            try:
                await seat_hold_collection.delete_many({
                    "event_id": str(e_id),
                    "seat_id": {"$in": requested_seats}
                })
            except Exception:
                pass

        response_data = {
            "booking_id": str(booking_oid),
            "_id": str(booking_oid),
            "id": str(booking_oid),
            "message": "",
            "booking_reference": booking_ref,
            "category": primary_category,
            "categories": distinct_categories,
            "items": booked_items,
            "unit_price": unit_price,
            "total_amount": total_amount,
            "payment_method": payment_method
        }

        if total_amount == 0.0:
            for b_it in booked_items:
                it_names = b_it.get("holder_names") or req.holder_names or []
                bg_tasks.add_task(
                    generate_tickets, str(booking_oid), booking_ref, str(e_id), b_it["ticket_type"], current_user["email"], b_it["quantity"], it_names, payment_method, "NOT_REQUIRED", category=b_it["category"]
                )
            response_data["message"] = "Free ticket booked and confirmed successfully."
            response_data["booking_status"] = BookingStatus.CONFIRMED.value
            response_data["payment_status"] = PaymentStatus.NOT_REQUIRED.value
            response_data["payment_status_display"] = "SUCCESS"
        elif payment_method in ["CASH", "OFFLINE"]:
            for b_it in booked_items:
                it_names = b_it.get("holder_names") or req.holder_names or []
                bg_tasks.add_task(
                    generate_tickets, str(booking_oid), booking_ref, str(e_id), b_it["ticket_type"], current_user["email"], b_it["quantity"], it_names, "CASH", "PENDING", category=b_it["category"]
                )
            response_data["message"] = f"Registration successful! Cash payment of ₹{total_amount:.2f} is pending at the event venue."
            response_data["booking_status"] = BookingStatus.CONFIRMED.value
            response_data["payment_status"] = PaymentStatus.PENDING.value
            response_data["payment_status_display"] = "PENDING"
            response_data["payment_method"] = "CASH"
        else:
            payment_info = await PaymentService.initiate_payment(
                booking_reference=booking_ref,
                amount=total_amount,
                notes={
                    "user_email": current_user["email"],
                    "booking_id": str(booking_oid),
                    "booking_reference": booking_ref,
                    "event_id": str(e_id)
                }
            )
            if payment_info.get("order_id"):
                await booking_collection.update_one(
                    {"_id": booking_oid},
                    {"$set": {"provider_order_id": payment_info["order_id"]}}
                )
            response_data["message"] = "Booking reserved. Proceed to payment."
            response_data["booking_status"] = BookingStatus.PENDING.value
            response_data["payment_status"] = PaymentStatus.PENDING.value
            response_data["payment_status_display"] = "PENDING"
            response_data["payment_method"] = "ONLINE"
            response_data["payment_info"] = payment_info

        # Complete idempotency record
        await IdempotencyManager.complete(clean_idem_key, response_data, status_code=200)

        # Fetch primary updated ticket metrics to return real-time remaining count
        updated_ticket = await ticket_collection.find_one({"_id": ObjectId(first_tid)})
        norm = TicketService.normalize_ticket_data(updated_ticket) if updated_ticket else {}
        response_data.update({
            "booking_id": str(booking_oid),
            "_id": str(booking_oid),
            "id": str(booking_oid),
            "ticket_id": str(first_tid),
            "total_tickets": norm.get("total_quantity", 0),
            "remaining_tickets": norm.get("available", 0),
            "available_seats": norm.get("available", 0),
            "total_seats": norm.get("total_quantity", 0),
            "sold_count": norm.get("sold_count", 0),
            "quantity_booked": total_quantity,
            "expires_at": expires_at.isoformat() if total_amount > 0.0 and expires_at else None,
            "sold_out": norm.get("is_sold_out", False)
        })

        # Broadcast live real-time booking event to Admin & Event Monitors
        try:
            from app.core.realtime_bus import event_bus
            bkg_broadcast = {
                "event": "booking_created",
                "booking_reference": booking_ref,
                "event_id": str(e_id),
                "category": primary_category,
                "quantity": total_quantity,
                "seats": getattr(req, "seats", None) or [],
                "user_name": current_user.get("name") or current_user.get("full_name") or "Attendee",
                "user_email": current_user["email"],
                "total_amount": total_amount,
                "payment_method": payment_method,
                "booking_status": response_data.get("booking_status", "PENDING"),
                "payment_status": response_data.get("payment_status", "PENDING"),
            }
            await event_bus.publish("admin:events", "BOOKING_CREATED", bkg_broadcast)
            await event_bus.publish(f"event:{str(e_id)}", "BOOKING_CREATED", bkg_broadcast)
        except Exception as be:
            logger.warning(f"Error publishing real-time booking event: {be}")

        return response_data

    except HTTPException as he:
        await IdempotencyManager.fail(clean_idem_key, str(he.detail))
        raise
    except Exception as e:
        logger.error(f"Error creating booking: {e}", exc_info=True)
        await IdempotencyManager.fail(clean_idem_key, str(e))
        raise HTTPException(status_code=500, detail="Failed to create booking due to a database transaction error.")

@router.get("/my")
async def get_my_bookings(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
):
    user_email = (current_user.get("email") or "").strip()
    now_utc = datetime.now(timezone.utc)
    bookings = await booking_collection.find({
        "$and": [
            {
                "$or": [
                    {"user_email": user_email},
                    {"user_email": user_email.lower()}
                ]
            },
            {
                "$or": [
                    {"booking_status": BookingStatus.CONFIRMED.value},
                    {"payment_status": {"$in": [PaymentStatus.PAID.value, PaymentStatus.NOT_REQUIRED.value, PaymentStatus.REFUNDED.value]}},
                    {"payment_method": {"$in": ["CASH", "OFFLINE"]}},
                    {
                        "booking_status": BookingStatus.PENDING.value,
                        "expires_at": {"$gt": now_utc}
                    }
                ]
            }
        ]
    }).sort("booked_at", -1).skip(skip).limit(limit).to_list(length=limit)

    # Batch-fetch events and issued tickets in 2 queries instead of 2*N sequential DB round-trips
    ev_oids = [ObjectId(b["event_id"]) for b in bookings if b.get("event_id") and ObjectId.is_valid(b["event_id"])]
    events_by_id: Dict[str, dict] = {}
    if ev_oids:
        ev_docs = await event_collection.find(
            {"_id": {"$in": list(set(ev_oids))}},
            {"title": 1, "date": 1, "time": 1, "venue": 1, "cover_image": 1, "categories": 1, "category": 1},
        ).to_list(length=len(ev_oids))
        events_by_id = {str(e["_id"]): e for e in ev_docs}

    b_ids = [str(b["_id"]) for b in bookings]
    b_refs = [b.get("booking_reference") for b in bookings if b.get("booking_reference")]
    tix_by_bid: Dict[str, List[dict]] = {}
    tix_by_ref: Dict[str, List[dict]] = {}
    if b_ids or b_refs:
        tix_or = []
        if b_ids:
            tix_or.append({"booking_id": {"$in": b_ids}})
        if b_refs:
            tix_or.append({"booking_ref": {"$in": b_refs}})
        all_tix = await issued_ticket_collection.find({"$or": tix_or}).to_list(length=max(len(bookings) * 10, 50))
        for t in all_tix:
            if t.get("booking_id"):
                tix_by_bid.setdefault(str(t["booking_id"]), []).append(t)
            if t.get("booking_ref"):
                tix_by_ref.setdefault(t["booking_ref"], []).append(t)

    for b in bookings:
        b["_id"] = str(b["_id"])
        ev = events_by_id.get(str(b.get("event_id") or ""))
        if ev:
            b["event_title"] = ev.get("title")
            b["event_date"] = ev.get("date")
            b["event_time"] = ev.get("time")
            b["event_venue"] = ev.get("venue")
            b["event_cover"] = ev.get("cover_image")
            b["event_categories"] = ev.get("categories", [])
            if not b.get("category"):
                b["category"] = ev.get("category") or b.get("ticket_type") or "General"
        if not b.get("category"):
            b["category"] = b.get("ticket_type") or "General"
        try:
            seen_tids = set()
            tix = []
            for cand in (tix_by_bid.get(b["_id"], []) + tix_by_ref.get(b.get("booking_reference") or "", [])):
                tid = str(cand.get("_id"))
                if tid not in seen_tids:
                    seen_tids.add(tid)
                    tix.append(cand)
            all_used = False
            if tix:
                all_used = all(bool(t.get("is_checked_in")) or (int(t.get("admitted_count", 0)) >= int(t.get("quantity", 1)) and int(t.get("admitted_count", 0)) > 0) or t.get("status") == "USED" for t in tix)
            if b.get("is_checked_in") or b.get("is_fully_used") or b.get("ticket_status") == "USED":
                all_used = True

            b["is_checked_in"] = all_used
            b["is_fully_used"] = all_used
            b["ticket_status"] = "USED" if all_used else b.get("ticket_status", "ACTIVE")
            b["status_display"] = "ALREADY_USED" if all_used else "ACTIVE"
            b["can_download"] = not all_used

            b["tickets"] = [{
                "ticket_ref": t.get("ticket_ref"),
                "quantity": int(t.get("quantity", b.get("quantity", 1))),
                "admitted_count": int(t.get("admitted_count", b.get("quantity", 1) if (t.get("is_checked_in") or all_used) else 0)),
                "is_checked_in": bool(t.get("is_checked_in")) or all_used,
                "is_fully_used": bool(t.get("is_checked_in")) or all_used,
                "status": "USED" if (bool(t.get("is_checked_in")) or all_used) else t.get("status", "ACTIVE"),
                "status_display": "ALREADY_USED" if (bool(t.get("is_checked_in")) or all_used) else "ACTIVE",
                "can_download": not (bool(t.get("is_checked_in")) or all_used),
                "check_in_time": t.get("check_in_time") or b.get("checked_in_at")
            } for t in tix]
        except Exception:
            b["tickets"] = []
    return bookings

async def _restore_booking_inventory(booking: dict, session=None) -> None:
    """Safely restores ticket tier `available` counts for single-tier or multi-tier bookings."""
    items = booking.get("items") or []
    restored_any = False
    for it in items:
        tid = it.get("ticket_id")
        qty = int(it.get("quantity") or 0)
        if tid and qty > 0 and ObjectId.is_valid(str(tid)):
            await ticket_collection.update_one(
                {"_id": ObjectId(str(tid))},
                {"$inc": {"available": qty}},
                session=session
            )
            restored_any = True

    if not restored_any:
        tid = booking.get("ticket_id")
        qty = int(booking.get("quantity") or 0)
        if tid and qty > 0 and ObjectId.is_valid(str(tid)):
            await ticket_collection.update_one(
                {"_id": ObjectId(str(tid))},
                {"$inc": {"available": qty}},
                session=session
            )


@router.post("/{booking_id}/cancel-pending")
async def cancel_pending_online_booking(booking_id: str, current_user: dict = Depends(get_current_user)):
    """
    Safely releases a PENDING online Razorpay booking when the user closes or
    abandons checkout before completing payment. Queries Razorpay first so a
    simultaneously captured payment is confirmed rather than cancelled.
    """
    clean_id = str(booking_id or "").strip()
    user_email = (current_user.get("email") or "").strip().lower()

    booking = None
    if ObjectId.is_valid(clean_id):
        booking = await booking_collection.find_one({"_id": ObjectId(clean_id)})
    if not booking:
        booking = await booking_collection.find_one({
            "$or": [
                {"booking_reference": clean_id},
                {"_id": clean_id}
            ]
        })
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    bkg_email = (booking.get("user_email") or "").strip().lower()
    if bkg_email and user_email and bkg_email != user_email and current_user.get("role") != "super_admin":
        raise HTTPException(status_code=403, detail="Unauthorized")

    b_status = (booking.get("booking_status") or "").upper()
    p_status = (booking.get("payment_status") or "").upper()
    if b_status in [BookingStatus.CANCELLED.value, BookingStatus.EXPIRED.value]:
        return {
            "status": "ALREADY_RELEASED",
            "cancelled": True,
            "confirmed": False,
            "released_seats": booking.get("seats", []),
        }

    if b_status == BookingStatus.CONFIRMED.value or p_status == PaymentStatus.PAID.value:
        return {
            "status": "ALREADY_CONFIRMED",
            "cancelled": False,
            "confirmed": True,
            "booking_reference": booking.get("booking_reference"),
        }

    if (booking.get("payment_method") or "ONLINE").upper() != "ONLINE":
        raise HTTPException(status_code=400, detail="Only pending online checkouts can be released via this endpoint.")

    provider_order_id = booking.get("provider_order_id")
    if provider_order_id and str(provider_order_id).startswith("order_") and not str(provider_order_id).startswith("order_rzp_"):
        try:
            client = PaymentService.get_client()
            if client:
                payments_resp = await asyncio.to_thread(client.order.payments, str(provider_order_id))
                items = payments_resp.get("items", []) if isinstance(payments_resp, dict) else []
                captured = next((p for p in items if p.get("status") == "captured"), None)
                if captured:
                    from app.services.payment_reconciliation import PaymentReconciliationService
                    await PaymentReconciliationService.confirm_booking_transactionally(
                        booking=booking,
                        payment_id=captured.get("id"),
                        order_id=str(provider_order_id),
                        payment_provider="RAZORPAY",
                        source="ABANDON_CHECK_CONFIRMATION",
                    )
                    return {
                        "status": "PAYMENT_CAPTURED",
                        "cancelled": False,
                        "confirmed": True,
                        "booking_reference": booking.get("booking_reference"),
                    }
        except Exception as e:
            logger.warning(f"Razorpay status probe skipped during cancel-pending for {booking.get('booking_reference')}: {e}")

    now_utc = datetime.now(timezone.utc)
    cancelled_now = False
    async with database_transaction() as session:
        up_res = await booking_collection.update_one(
            {
                "_id": booking["_id"],
                "booking_status": BookingStatus.PENDING.value,
                "payment_status": PaymentStatus.PENDING.value,
            },
            {
                "$set": {
                    "booking_status": BookingStatus.CANCELLED.value,
                    "payment_status": PaymentStatus.FAILED.value,
                    "payment_status_display": "CANCELLED",
                    "cancelled_at": now_utc,
                    "cancellation_reason": "CHECKOUT_ABANDONED",
                }
            },
            session=session,
        )
        if up_res.modified_count == 1:
            await _restore_booking_inventory(booking, session=session)
            cancelled_now = True

    if cancelled_now:
        try:
            from app.core.realtime_bus import event_bus
            await event_bus.publish(f"event:{str(booking.get('event_id', ''))}", "BOOKING_CANCELLED", {
                "booking_reference": booking.get("booking_reference"),
                "seats": booking.get("seats", []),
            })
        except Exception:
            pass

    return {
        "status": "CANCELLED" if cancelled_now else "ALREADY_RELEASED",
        "cancelled": True,
        "confirmed": False,
        "released_seats": booking.get("seats", []),
    }


@router.post("/{booking_id}/cancel")
async def cancel_my_booking(booking_id: str, current_user: dict = Depends(get_current_user)):
    try:
        b_id = ObjectId(booking_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid booking ID")
        
    booking = await booking_collection.find_one({"_id": b_id, "user_email": current_user["email"]})
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
        
    if booking.get("booking_status") in [BookingStatus.CANCELLED.value, BookingStatus.EXPIRED.value]:
        raise HTTPException(status_code=400, detail="Booking already cancelled or expired")
        
    was_confirmed = (booking.get("booking_status") == BookingStatus.CONFIRMED.value)
    up_res = await booking_collection.update_one(
        {
            "_id": b_id,
            "booking_status": {"$nin": [BookingStatus.CANCELLED.value, BookingStatus.EXPIRED.value]}
        },
        {"$set": {"booking_status": BookingStatus.CANCELLED.value}}
    )
    if up_res.modified_count == 0:
        raise HTTPException(status_code=400, detail="Booking already cancelled or expired")
    
    # Restore available ticket inventory only once
    await _restore_booking_inventory(booking)

    # If booking was confirmed, decrement registered_count on event
    if was_confirmed and ObjectId.is_valid(booking.get("event_id")):
        await event_collection.update_one(
            {"_id": ObjectId(booking["event_id"])},
            {"$inc": {"registered_count": -booking["quantity"]}}
        )
    
    if booking.get("payment_status") == PaymentStatus.PAID.value:
        await PaymentService.process_refund(booking["booking_reference"], booking["total_amount"])
        await booking_collection.update_one({"_id": b_id}, {"$set": {"payment_status": PaymentStatus.REFUNDED.value}})
        
    await issued_ticket_collection.update_many({"booking_id": booking_id}, {"$set": {"is_valid": False}})
    
    return {"message": "Booking cancelled and inventory restored"}

@router.get("/my-tickets")
async def get_my_tickets(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
):
    user_email = (current_user.get("email") or "").strip()
    tickets = await issued_ticket_collection.find({
        "$or": [
            {"holder_email": user_email},
            {"holder_email": user_email.lower()},
            {"user_email": user_email},
            {"user_email": user_email.lower()}
        ]
    }).sort("issued_at", -1).skip(skip).limit(limit).to_list(length=limit)

    # Batch-fetch associated bookings and events in 2 queries instead of 3*N sequential queries
    b_oids = [ObjectId(t["booking_id"]) for t in tickets if t.get("booking_id") and ObjectId.is_valid(t["booking_id"])]
    bookings_by_id: Dict[str, dict] = {}
    if b_oids:
        b_docs = await booking_collection.find(
            {"_id": {"$in": list(set(b_oids))}},
            {"is_checked_in": 1, "is_fully_used": 1, "ticket_status": 1, "total_amount": 1, "unit_price": 1, "booking_reference": 1, "payment_method": 1, "payment_status": 1, "seats": 1, "holder_names": 1},
        ).to_list(length=len(b_oids))
        bookings_by_id = {str(b["_id"]): b for b in b_docs}

    ev_oids = [ObjectId(t["event_id"]) for t in tickets if t.get("event_id") and ObjectId.is_valid(t["event_id"])]
    events_by_id: Dict[str, dict] = {}
    if ev_oids:
        ev_docs = await event_collection.find(
            {"_id": {"$in": list(set(ev_oids))}},
            {"title": 1, "date": 1, "time": 1, "venue": 1, "card_image_url": 1, "image_url": 1, "banner_url": 1, "banner_image_url": 1, "cover_image": 1, "base_price": 1, "categories": 1, "category": 1},
        ).to_list(length=len(ev_oids))
        events_by_id = {str(e["_id"]): e for e in ev_docs}

    for t in tickets:
        t["_id"] = str(t["_id"])
        b_check = bookings_by_id.get(str(t.get("booking_id") or ""))

        # Check associated booking if ticket is not yet marked checked in
        if not t.get("is_checked_in") and b_check:
            if b_check.get("is_checked_in") or b_check.get("is_fully_used") or b_check.get("ticket_status") == "USED":
                t["is_checked_in"] = True
                t["status"] = "USED"

        # Normalize quantity and admissions
        qty = int(t.get("quantity") or 1)
        admitted = int(t.get("admitted_count", 0))
        if t.get("is_checked_in") and admitted == 0:
            admitted = qty
        is_used = bool(t.get("is_checked_in")) or (qty > 0 and admitted >= qty and admitted > 0) or (t.get("status") == "USED")
        
        t["quantity"] = qty
        t["admitted_count"] = admitted
        t["remaining_count"] = max(0, qty - admitted)
        t["is_checked_in"] = is_used
        t["is_fully_used"] = is_used
        t["status"] = "USED" if is_used else ("PARTIALLY_USED" if admitted > 0 else "ACTIVE")
        t["status_display"] = "ALREADY_USED" if is_used else ("PARTIALLY_USED" if admitted > 0 else "ACTIVE")
        t["can_download"] = not is_used

        e = events_by_id.get(str(t.get("event_id") or ""))
        if e:
            t["event_title"] = e.get("title") or t.get("event_title")
            t["event_date"] = e.get("date") or t.get("event_date")
            t["event_time"] = e.get("time") or t.get("event_time")
            t["event_venue"] = e.get("venue") or t.get("event_venue")
            cover_img = (
                e.get("card_image_url")
                or e.get("image_url")
                or e.get("banner_url")
                or e.get("banner_image_url")
                or e.get("cover_image")
                or t.get("event_cover")
            )
            t["event_cover"] = cover_img
            t["event_image"] = cover_img
            t["base_price"] = e.get("base_price")
            t["categories"] = e.get("categories", [])
            if not t.get("category"):
                t["category"] = e.get("category") or t.get("ticket_type") or "General"
        if not t.get("category"):
            t["category"] = t.get("ticket_type") or "General"
        if b_check:
            total_amt = b_check.get("total_amount")
            unit_amt = b_check.get("unit_price")
            if unit_amt is None and total_amt is not None and qty > 0:
                unit_amt = round(total_amt / qty, 2)
            t["unit_price"] = unit_amt
            t["total_amount"] = total_amt
            t["total_booking_amount"] = total_amt
            t["total_price"] = total_amt
            # When booking has multiple tickets (e.g. 5 tickets for ₹12,500), the pass price displays total amount ₹12,500
            t["price"] = total_amt if (total_amt is not None and qty > 1) else (unit_amt or total_amt or t.get("price"))
            t["booking_ref"] = b_check.get("booking_reference")
            t["payment_method"] = b_check.get("payment_method", t.get("payment_method", "ONLINE"))
            t["payment_status"] = b_check.get("payment_status", t.get("payment_status", "PENDING"))
            if not t.get("seats") and b_check.get("seats"):
                t["seats"] = b_check.get("seats")
            if not t.get("seat") and t.get("seats"):
                t["seat"] = ", ".join(t["seats"])
            if (not t.get("holder_names") or t.get("holder_names") == ["Attendee"]) and b_check.get("holder_names"):
                t["holder_names"] = b_check.get("holder_names")
                first_holder = t["holder_names"][0]
                t["holder_name"] = first_holder + (f" (+{qty - 1} Guests)" if qty > 1 else "")
    return tickets

@router.get("/tickets/{ticket_ref}/qr")
async def get_ticket_qr(ticket_ref: str, current_user: dict = Depends(get_current_user)):
    ticket = await issued_ticket_collection.find_one({"ticket_ref": ticket_ref, "holder_email": current_user["email"]})
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    
    b64_qr = TicketService.generate_qr_image_base64(ticket["qr_token"])
    return {"qr_image": b64_qr}

@router.get("/tickets/{ticket_ref}/google-wallet")
async def google_wallet_save_link(ticket_ref: str, current_user: dict = Depends(get_current_user)):
    """Signed 'Add to Google Wallet' link for the caller's own ticket."""
    from app.services import google_wallet_service as gw

    if not gw.is_configured():
        raise HTTPException(status_code=503, detail="Google Wallet isn't enabled on the server yet.")

    clean_ref = ticket_ref.strip()
    email = (current_user.get("email") or "").strip()
    ticket = await issued_ticket_collection.find_one({
        "ticket_ref": clean_ref,
        "$or": [{"holder_email": email}, {"holder_email": email.lower()}],
    })
    if not ticket:
        ticket = await issued_ticket_collection.find_one({"ticket_ref": clean_ref})
        if not ticket or (ticket.get("holder_email") != email and current_user.get("role") not in ["ADMIN", "SUPERADMIN"]):
            raise HTTPException(status_code=404, detail="Ticket not found")

    if ticket.get("is_checked_in") or ticket.get("status") == "USED" or ticket.get("is_fully_used"):
        raise HTTPException(status_code=400, detail="This ticket has already been used for entry.")
    if str(ticket.get("status") or "").upper() in ("CANCELLED", "REFUNDED", "EXPIRED"):
        raise HTTPException(status_code=400, detail="This ticket is no longer valid.")

    event = None
    if ticket.get("event_id") and ObjectId.is_valid(str(ticket["event_id"])):
        event = await event_collection.find_one({"_id": ObjectId(str(ticket["event_id"]))})

    holder_names = ticket.get("holder_names") or []
    holder = (holder_names[0] if holder_names else None) or ticket.get("holder_name") or current_user.get("name") or "Attendee"

    try:
        url = gw.build_save_url(ticket=ticket, event=event, holder_name=holder)
    except gw.WalletNotConfigured as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error(f"Google Wallet link failed for {clean_ref}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Couldn't create the Google Wallet pass.")
    return {"save_url": url}

@router.post("/tickets/{ticket_ref}/send-email")
async def send_ticket_email_manual(ticket_ref: str, current_user: dict = Depends(get_current_user)):
    """Allows attendee to receive or re-send their ultra-pro admission pass & QR code directly to their email inbox."""
    clean_ref = ticket_ref.strip()
    ticket = await issued_ticket_collection.find_one({
        "ticket_ref": clean_ref,
        "$or": [
            {"holder_email": current_user["email"]},
            {"holder_email": current_user["email"].lower()}
        ]
    })
    if not ticket:
        ticket = await issued_ticket_collection.find_one({"ticket_ref": clean_ref})
        if not ticket or (ticket.get("holder_email") != current_user["email"] and current_user.get("role") not in ["ADMIN", "SUPERADMIN"]):
            raise HTTPException(status_code=404, detail="Ticket not found")

    if ticket.get("is_checked_in") or ticket.get("status") == "USED" or ticket.get("is_fully_used"):
        raise HTTPException(
            status_code=400,
            detail="Ticket has already been used for gate entry. Download and re-issuance are disabled."
        )

    event = None
    if ticket.get("event_id") and ObjectId.is_valid(ticket["event_id"]):
        event = await event_collection.find_one({"_id": ObjectId(ticket["event_id"])})

    booking = None
    if ticket.get("booking_id") and ObjectId.is_valid(ticket["booking_id"]):
        booking = await booking_collection.find_one({"_id": ObjectId(ticket["booking_id"])})
    elif ticket.get("booking_ref"):
        booking = await booking_collection.find_one({"booking_reference": ticket["booking_ref"]})

    ev_title = (event.get("title") if event else None) or ticket.get("event_title") or "Official Live Event"
    ev_date = (event.get("date") if event else None) or ticket.get("event_date")
    ev_time = (event.get("time") if event else None) or ticket.get("event_time")
    ev_venue = (event.get("venue") if event else None) or ticket.get("event_venue") or "Official Event Arena"
    ev_cover = (
        (event.get("card_image_url") or event.get("image_url") or event.get("banner_url") or event.get("banner_image_url") or event.get("cover_image"))
        if event else ticket.get("event_cover")
    )
    ev_schedule = f"{ev_date} • {ev_time}" if (ev_date and ev_time) else (ev_date or ev_time or "")

    qty = int(ticket.get("quantity") or (booking.get("quantity") if booking else 1) or 1)
    seats = ticket.get("seats") or (booking.get("seats") if booking else [])
    holder_names = ticket.get("holder_names") or (booking.get("holder_names") if booking else [])
    primary_name = holder_names[0] if holder_names else (ticket.get("holder_name") or current_user.get("name") or "Attendee")
    category = ticket.get("category") or ticket.get("ticket_type") or (booking.get("category") if booking else "General Access")
    
    total_amount = (booking.get("total_amount") if booking else None) or ticket.get("total_amount") or ticket.get("total_booking_amount")
    unit_price = (booking.get("unit_price") if booking else None) or ticket.get("unit_price")
    if unit_price is None and total_amount is not None and qty > 0:
        unit_price = round(total_amount / qty, 2)
    payment_method = ticket.get("payment_method") or (booking.get("payment_method") if booking else "ONLINE")
    payment_status = ticket.get("payment_status") or (booking.get("payment_status") if booking else "PAID")

    from app.services.email import EmailService
    sent = EmailService.send_ticket_confirmation(
        email=current_user["email"],
        name=primary_name,
        event_title=ev_title,
        ticket_reference=ticket["ticket_ref"],
        booking_reference=ticket.get("booking_ref") or (booking.get("booking_reference") if booking else None),
        event_date=ev_schedule,
        venue=ev_venue,
        quantity=qty,
        category=category,
        seats=seats,
        holder_names=holder_names,
        total_amount=total_amount,
        unit_price=unit_price,
        payment_method=payment_method,
        payment_status=payment_status,
        event_cover=ev_cover,
        qr_token=ticket.get("qr_token"),
        event_id=str(event["_id"]) if event else ticket.get("event_id")
    )

    return {
        "success": True,
        "message": f"Admission pass and QR code have been dispatched to {current_user['email']}",
        "email": current_user["email"],
        "ticket_ref": ticket["ticket_ref"]
    }
