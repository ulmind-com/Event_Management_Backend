import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, List
from bson import ObjectId
import razorpay

from app.core.database import (
    booking_collection,
    event_collection,
    ticket_collection,
    issued_ticket_collection,
    competition_registration_collection,
    competition_collection,
    vip_booking_collection,
    merchandise_order_collection,
    webhook_event_collection,
    payment_recovery_collection,
)
from app.core.transactions import database_transaction
from app.services.payment import PaymentService
from app.schemas.booking import BookingStatus, PaymentStatus

logger = logging.getLogger("eventora.payment_reconciliation")


class PaymentReconciliationService:
    """
    Production-grade Payment Reconciliation & Failure Recovery Service.
    Guarantees state synchronization between Razorpay Gateway and MongoDB.
    
    Eliminates data inconsistency when:
    - User pays successfully on Razorpay, but server crashes before order creation/confirmation.
    - Webhooks arrive out-of-order or duplicate.
    - Client drops connection after payment without calling /verify-payment.
    """

    _worker_task: Optional[asyncio.Task] = None
    _worker_running: bool = False

    # ──────────────────────────────────────────────────────────────────────────
    # 1. Webhook Deduplication & Event Audit
    # ──────────────────────────────────────────────────────────────────────────

    @classmethod
    async def record_and_deduplicate_webhook(
        cls,
        event_id: Optional[str],
        event_type: str,
        payment_id: Optional[str],
        order_id: Optional[str],
        payload: Dict[str, Any]
    ) -> bool:
        """
        Deduplicates incoming webhooks at database-level.
        Returns True if this is a NEW event (should process).
        Returns False if this event was already processed (duplicate - acknowledge without re-running).
        """
        dedup_key = event_id or f"{event_type}:{order_id}:{payment_id}"
        now_utc = datetime.now(timezone.utc)

        existing = await webhook_event_collection.find_one({"event_key": dedup_key})
        if existing:
            logger.info(f"Duplicate webhook event detected and safely skipped: {dedup_key}")
            return False

        try:
            await webhook_event_collection.insert_one({
                "event_key": dedup_key,
                "event_id": event_id,
                "event_type": event_type,
                "payment_id": payment_id,
                "order_id": order_id,
                "status": "PROCESSING",
                "received_at": now_utc,
                "payload_summary": {
                    "event": event_type,
                    "payment_id": payment_id,
                    "order_id": order_id
                }
            })
            return True
        except Exception as e:
            # Duplicate key error or write collision
            logger.info(f"Concurrent duplicate webhook skipped for key {dedup_key}: {e}")
            return False

    @classmethod
    async def mark_webhook_completed(cls, event_key: str):
        """Marks webhook event as successfully processed."""
        try:
            await webhook_event_collection.update_one(
                {"event_key": event_key},
                {"$set": {"status": "COMPLETED", "processed_at": datetime.now(timezone.utc)}}
            )
        except Exception as e:
            logger.warning(f"Failed to mark webhook completed for {event_key}: {e}")

    # ──────────────────────────────────────────────────────────────────────────
    # 2. Transactional Booking Confirmation & Recovery
    # ──────────────────────────────────────────────────────────────────────────

    @classmethod
    async def confirm_booking_transactionally(
        cls,
        booking: Dict[str, Any],
        payment_id: str,
        order_id: str,
        payment_provider: str = "RAZORPAY",
        source: str = "VERIFICATION"
    ) -> Dict[str, Any]:
        """
        Executes atomic database transaction to confirm an event ticket booking:
        - Updates booking payment_status to PAID
        - Increments event registered_count
        - Generates and inserts tickets into issued_ticket_collection
        All steps commit atomically or rollback cleanly!
        """
        b_id = booking["_id"]
        booking_ref = booking["booking_reference"]
        event_id = booking.get("event_id")
        quantity = booking.get("quantity", 1)
        user_email = booking.get("user_email")
        category = booking.get("category", "General")
        ticket_type = booking.get("ticket_type", "PaidTicket")
        total_amount = booking.get("total_amount", 0.0)
        seats = booking.get("seats", [])
        holder_names = booking.get("holder_names", [])

        # Idempotency check before transaction
        if booking.get("payment_status") == PaymentStatus.PAID.value:
            return {
                "status": "ALREADY_CONFIRMED",
                "booking_reference": booking_ref,
                "message": "Booking is already confirmed and paid."
            }

        from app.services.ticket import TicketService

        # Fetch event metadata for ticket generation
        ev_doc = None
        if ObjectId.is_valid(event_id):
            ev_doc = await event_collection.find_one({"_id": ObjectId(event_id)})

        ev_title = ev_doc.get("title", "Event Admission") if ev_doc else "Event Admission"
        ev_date = ev_doc.get("date") if ev_doc else ""
        ev_time = ev_doc.get("time") if ev_doc else ""
        ev_venue = ev_doc.get("venue") if ev_doc else ""
        cover_img = (
            ev_doc.get("card_image_url")
            or ev_doc.get("image_url")
            or ev_doc.get("cover_image")
        ) if ev_doc else ""

        # Prepare ticket docs
        import uuid
        ticket_ref = f"TKT-{uuid.uuid4().hex[:8].upper()}"
        qr_token = TicketService.generate_qr_token(ticket_ref, booking_ref)
        holder_names_list = [n for n in (holder_names or []) if n]
        primary_name = holder_names_list[0] if holder_names_list else "Attendee"
        holder_display = primary_name + (f" (+{quantity - 1} Guests)" if quantity > 1 else "")
        seats_list = [str(s).strip() for s in (seats or []) if s]

        ticket_doc = {
            "ticket_ref": ticket_ref,
            "booking_id": str(b_id),
            "booking_ref": booking_ref,
            "event_id": str(event_id),
            "event_title": ev_title,
            "event_date": ev_date,
            "event_time": ev_time,
            "event_venue": ev_venue,
            "event_cover": cover_img,
            "event_image": cover_img,
            "category": category,
            "ticket_type": ticket_type,
            "holder_email": user_email,
            "holder_name": holder_display,
            "holder_names": holder_names_list if holder_names_list else [primary_name],
            "quantity": quantity,
            "seats": seats_list,
            "seat": seats_list[0] if seats_list else None,
            "admitted_count": 0,
            "is_checked_in": False,
            "check_in_time": None,
            "status": "ACTIVE",
            "qr_token": qr_token,
            "unit_price": booking.get("unit_price", total_amount),
            "total_amount": total_amount,
            "total_booking_amount": total_amount,
            "total_price": total_amount,
            "price": total_amount,
            "payment_method": booking.get("payment_method", "ONLINE"),
            "payment_status": "PAID",
            "payment_reference": payment_id,
            "issued_at": datetime.now(timezone.utc)
        }

        # ── Execute Multi-Document ACID Transaction ──
        async with database_transaction() as session:
            # 1. Update Booking
            await booking_collection.update_one(
                {"_id": b_id, "payment_status": {"$ne": PaymentStatus.PAID.value}},
                {"$set": {
                    "payment_status": PaymentStatus.PAID.value,
                    "booking_status": BookingStatus.CONFIRMED.value,
                    "payment_reference": payment_id,
                    "provider_order_id": order_id,
                    "payment_provider": payment_provider,
                    "confirmed_at": datetime.now(timezone.utc),
                    "reconciliation_source": source
                }},
                session=session
            )

            # 2. Increment Event Attendance Count
            if ObjectId.is_valid(event_id):
                await event_collection.update_one(
                    {"_id": ObjectId(event_id)},
                    {"$inc": {"registered_count": quantity}},
                    session=session
                )

            # 3. Insert Issued Tickets
            await issued_ticket_collection.insert_one(ticket_doc, session=session)

        logger.info(f"Transaction committed: Confirmed booking {booking_ref} via {source}")

        # Post-transaction asynchronous side effects (Notifications & Real-time Live Broadcast)
        asyncio.create_task(cls._dispatch_booking_notifications(booking, b_id, payment_id, quantity))
        try:
            from app.core.realtime_bus import event_bus
            event_bus.publish_sync("admin:events", "PAYMENT_CONFIRMED", {
                "booking_reference": booking_ref,
                "event_id": str(event_id),
                "payment_id": payment_id,
                "quantity": quantity,
                "payment_status": "PAID",
                "booking_status": "CONFIRMED",
                "seats": booking.get("seats") or [],
                "user_name": booking.get("user_name"),
                "user_email": booking.get("user_email"),
                "total_amount": booking.get("total_amount")
            })
            if str(event_id):
                event_bus.publish_sync(f"event:{str(event_id)}", "PAYMENT_CONFIRMED", {
                    "booking_reference": booking_ref,
                    "event_id": str(event_id),
                    "seats": booking.get("seats") or []
                })
        except Exception:
            pass

        return {
            "status": "SUCCESS",
            "booking_reference": booking_ref,
            "payment_id": payment_id,
            "message": "Payment verified and booking confirmed successfully."
        }

    @classmethod
    async def confirm_competition_registration_transactionally(
        cls,
        reg: Dict[str, Any],
        payment_id: str,
        order_id: str,
        payment_provider: str = "RAZORPAY",
        source: str = "VERIFICATION"
    ) -> Dict[str, Any]:
        """
        Executes atomic database transaction to confirm a competition registration:
        - Updates registration status to CONFIRMED and payment_status to PAID
        - Increments competition registered_count
        Commits atomically or rolls back cleanly.
        """
        r_id = reg["_id"]
        reg_ref = reg["registration_reference"]
        comp_id = reg.get("competition_id")

        if reg.get("payment_status") == PaymentStatus.PAID.value and reg.get("status") == "CONFIRMED":
            return {
                "status": "ALREADY_CONFIRMED",
                "reference": reg_ref,
                "message": "Registration is already confirmed and paid."
            }

        async with database_transaction() as session:
            await competition_registration_collection.update_one(
                {"_id": r_id, "payment_status": {"$ne": PaymentStatus.PAID.value}},
                {"$set": {
                    "status": "CONFIRMED",
                    "payment_status": PaymentStatus.PAID.value,
                    "payment_reference": payment_id,
                    "provider_order_id": order_id,
                    "payment_provider": payment_provider,
                    "paid_at": datetime.now(timezone.utc),
                    "reconciliation_source": source
                }},
                session=session
            )

            if ObjectId.is_valid(comp_id):
                await competition_collection.update_one(
                    {"_id": ObjectId(comp_id)},
                    {"$inc": {"registered_count": 1}},
                    session=session
                )

        logger.info(f"Transaction committed: Confirmed competition registration {reg_ref} via {source}")

        # Post-commit notification & Real-time Live Broadcast
        asyncio.create_task(cls._dispatch_competition_notification(reg, payment_id))
        try:
            from app.core.realtime_bus import event_bus
            event_bus.publish_sync("admin:competitions", "COMPETITION_REGISTRATION_CONFIRMED", {
                "registration_reference": reg_ref,
                "competition_id": str(comp_id),
                "user_email": reg.get("user_email"),
                "user_name": reg.get("user_name"),
                "status": "CONFIRMED",
                "payment_status": "PAID"
            })
            if str(comp_id):
                event_bus.publish_sync(f"competition:{str(comp_id)}", "COMPETITION_REGISTRATION_CONFIRMED", {
                    "registration_reference": reg_ref,
                    "competition_id": str(comp_id)
                })
        except Exception:
            pass

        return {
            "status": "SUCCESS",
            "reference": reg_ref,
            "payment_id": payment_id,
            "message": "Competition registration confirmed successfully."
        }

    # ──────────────────────────────────────────────────────────────────────────
    # 3. Background Failure Recovery & Reconciliation Worker
    # ──────────────────────────────────────────────────────────────────────────

    @classmethod
    async def _expire_unpaid_online_booking(cls, booking_doc: dict, now_utc: datetime) -> bool:
        """Atomically expires an unpaid PENDING online booking and restores ticket inventory."""
        async with database_transaction() as session:
            up_res = await booking_collection.update_one(
                {
                    "_id": booking_doc["_id"],
                    "booking_status": BookingStatus.PENDING.value,
                    "payment_status": PaymentStatus.PENDING.value,
                },
                {
                    "$set": {
                        "booking_status": BookingStatus.EXPIRED.value,
                        "payment_status": PaymentStatus.FAILED.value,
                        "payment_status_display": "EXPIRED",
                        "expired_at": now_utc,
                        "cancellation_reason": "PAYMENT_TTL_EXPIRED",
                    }
                },
                session=session,
            )
            if up_res.modified_count == 0:
                return False

            items = booking_doc.get("items") or []
            restored_any = False
            for it in items:
                tid = it.get("ticket_id")
                qty = int(it.get("quantity") or 0)
                if tid and qty > 0 and ObjectId.is_valid(str(tid)):
                    await ticket_collection.update_one(
                        {"_id": ObjectId(str(tid))},
                        {"$inc": {"available": qty}},
                        session=session,
                    )
                    restored_any = True

            if not restored_any:
                tid = booking_doc.get("ticket_id")
                qty = int(booking_doc.get("quantity") or 0)
                if tid and qty > 0 and ObjectId.is_valid(str(tid)):
                    await ticket_collection.update_one(
                        {"_id": ObjectId(str(tid))},
                        {"$inc": {"available": qty}},
                        session=session,
                    )
        return True

    @classmethod
    async def reconcile_pending_payments(cls) -> Dict[str, Any]:
        """
        Scans all pending transactions older than 5 minutes.
        Queries Razorpay API to inspect actual payment status.
        If Razorpay has captured the payment -> recovers and confirms the order automatically!
        If Razorpay payment was never completed past TTL -> expires booking and restores inventory.
        """
        client = PaymentService.get_client()
        now_utc = datetime.now(timezone.utc)
        min_age = now_utc - timedelta(minutes=5)
        max_age = now_utc - timedelta(days=7)

        recovered_bookings = 0
        expired_bookings = 0
        recovered_competitions = 0

        # 1. Check Pending Online Bookings (both past expires_at or >5m old)
        pending_bookings = await booking_collection.find({
            "booking_status": BookingStatus.PENDING.value,
            "payment_status": PaymentStatus.PENDING.value,
            "booked_at": {"$lt": min_age, "$gt": max_age}
        }).to_list(length=200)

        for b in pending_bookings:
            order_id = b.get("provider_order_id")
            expires_at = b.get("expires_at")
            if isinstance(expires_at, datetime) and expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            is_past_ttl = bool(expires_at <= now_utc) if isinstance(expires_at, datetime) else True

            if not client or not order_id or str(order_id).startswith("order_rzp_"):
                if is_past_ttl and (b.get("payment_method") or "ONLINE").upper() == "ONLINE":
                    if await cls._expire_unpaid_online_booking(b, now_utc):
                        expired_bookings += 1
                continue

            try:
                # Query Razorpay for payments made towards this order
                payments_resp = await asyncio.to_thread(client.order.payments, order_id)
                items = payments_resp.get("items", []) if isinstance(payments_resp, dict) else []

                captured_payment = next(
                    (p for p in items if p.get("status") == "captured"),
                    None
                )

                if captured_payment:
                    pay_id = captured_payment.get("id")
                    logger.info(f"Auto-recovering captured booking payment for {b.get('booking_reference')}: {pay_id}")
                    await cls.confirm_booking_transactionally(
                        booking=b,
                        payment_id=pay_id,
                        order_id=order_id,
                        payment_provider="RAZORPAY",
                        source="BACKGROUND_RECONCILIATION"
                    )
                    recovered_bookings += 1

                    # Record in recovery audit
                    await payment_recovery_collection.insert_one({
                        "type": "booking",
                        "reference": b.get("booking_reference"),
                        "order_id": order_id,
                        "payment_id": pay_id,
                        "status": "RECOVERED_AUTOMATICALLY",
                        "recovered_at": now_utc
                    })
                elif is_past_ttl and (b.get("payment_method") or "ONLINE").upper() == "ONLINE":
                    if await cls._expire_unpaid_online_booking(b, now_utc):
                        expired_bookings += 1
                        logger.info(f"Expired unpaid online booking {b.get('booking_reference')} and restored seats.")
            except Exception as e:
                logger.error(f"Error checking Razorpay order {order_id} for booking: {e}")

        # 2. Check Pending Competition Registrations
        if not client:
            return {
                "recovered_bookings": recovered_bookings,
                "expired_bookings": expired_bookings,
                "recovered_competitions": 0,
                "status": "PARTIAL_NO_CLIENT",
            }
        pending_regs = await competition_registration_collection.find({
            "payment_status": "PENDING",
            "provider_order_id": {"$exists": True, "$ne": None},
            "registered_at": {"$lt": min_age, "$gt": max_age}
        }).to_list(length=100)

        for reg in pending_regs:
            order_id = reg.get("provider_order_id")
            if not order_id or order_id.startswith("order_rzp_"):
                continue

            try:
                payments_resp = await asyncio.to_thread(client.order.payments, order_id)
                items = payments_resp.get("items", []) if isinstance(payments_resp, dict) else []
                captured_payment = next((p for p in items if p.get("status") == "captured"), None)

                if captured_payment:
                    pay_id = captured_payment.get("id")
                    logger.info(f"Auto-recovering captured competition payment for {reg.get('registration_reference')}: {pay_id}")
                    await cls.confirm_competition_registration_transactionally(
                        reg=reg,
                        payment_id=pay_id,
                        order_id=order_id,
                        payment_provider="RAZORPAY",
                        source="BACKGROUND_RECONCILIATION"
                    )
                    recovered_competitions += 1

                    await payment_recovery_collection.insert_one({
                        "type": "competition_registration",
                        "reference": reg.get("registration_reference"),
                        "order_id": order_id,
                        "payment_id": pay_id,
                        "status": "RECOVERED_AUTOMATICALLY",
                        "recovered_at": now_utc
                    })
            except Exception as e:
                logger.error(f"Error checking Razorpay order {order_id} for competition reg: {e}")

        logger.info(
            f"Payment reconciliation cycle complete: {recovered_bookings} bookings recovered, "
            f"{expired_bookings} unpaid online bookings expired, {recovered_competitions} competitions recovered."
        )
        return {
            "recovered_bookings": recovered_bookings,
            "expired_bookings": expired_bookings,
            "recovered_competitions": recovered_competitions,
            "timestamp": now_utc.isoformat()
        }

    # ──────────────────────────────────────────────────────────────────────────
    # 4. Asynchronous Side-Effect Helpers
    # ──────────────────────────────────────────────────────────────────────────

    @classmethod
    async def _dispatch_booking_notifications(cls, booking: dict, b_id: Any, payment_id: str, quantity: int):
        user_email = booking.get("user_email")
        booking_ref = booking.get("booking_reference")
        total_amount = booking.get("total_amount", 0.0)

        try:
            from app.services.notification_service import NotificationService
            from app.core.notification_types import NotificationType, NotificationPriority, SoundCategory
            from app.schemas.notification import NotificationCreate

            await NotificationService.create_notification(NotificationCreate(
                recipient_user_id=user_email,
                notification_type=NotificationType.PAYMENT_CONFIRMATION,
                title="Payment Confirmed",
                message=f"Your payment of ₹{total_amount:.2f} for booking {booking_ref} has been verified.",
                resource_type="booking",
                resource_id=str(b_id),
                action_url=f"/bookings/{b_id}",
                priority=NotificationPriority.HIGH,
                sound_category=SoundCategory.SUCCESS,
                deduplication_key=f"pay_conf_{payment_id}",
                source_module="payments",
                source_event_id=booking_ref,
            ))
        except Exception as e:
            logger.warning(f"Notification error: {e}")

        try:
            from app.services.email import EmailService
            ev_doc = await event_collection.find_one({"_id": ObjectId(booking["event_id"])}) if ObjectId.is_valid(booking.get("event_id")) else None
            ev_title = ev_doc.get("title", "Event") if ev_doc else "Event"
            ev_date = ev_doc.get("date", "") if ev_doc else ""
            ev_venue = ev_doc.get("venue", "") if ev_doc else ""

            await EmailService.send_ticket_confirmation_email(
                recipient_email=user_email,
                booking_reference=booking_ref,
                event_title=ev_title,
                event_date=ev_date,
                event_venue=ev_venue,
                ticket_quantity=quantity,
                ticket_category=booking.get("category", "General"),
                total_amount=total_amount,
                tickets=[]
            )
        except Exception as e:
            logger.warning(f"Email dispatch error: {e}")

    @classmethod
    async def _dispatch_competition_notification(cls, reg: dict, payment_id: str):
        user_email = reg.get("user_email")
        reg_ref = reg.get("registration_reference")
        fee = reg.get("fee", 0.0)
        try:
            from app.services.notification_service import NotificationService
            from app.core.notification_types import NotificationType, NotificationPriority, SoundCategory
            from app.schemas.notification import NotificationCreate

            await NotificationService.create_notification(NotificationCreate(
                recipient_user_id=user_email,
                notification_type=NotificationType.PAYMENT_CONFIRMATION,
                title="Entry Fee Confirmed",
                message=f"Your entry fee payment of ₹{fee:.2f} for competition registration {reg_ref} has been verified.",
                resource_type="competition_registration",
                resource_id=str(reg.get("_id")),
                action_url=f"/competitions/{reg.get('competition_id')}",
                priority=NotificationPriority.HIGH,
                sound_category=SoundCategory.SUCCESS,
                deduplication_key=f"pay_comp_{payment_id}",
                source_module="competitions",
                source_event_id=reg_ref,
            ))
        except Exception:
            pass

    # ──────────────────────────────────────────────────────────────────────────
    # 5. Background Loop Lifecycle
    # ──────────────────────────────────────────────────────────────────────────

    @classmethod
    async def _worker_loop(cls, interval_seconds: int = 900, initial_delay_seconds: int = 0):
        if initial_delay_seconds > 0:
            try:
                await asyncio.sleep(initial_delay_seconds)
            except asyncio.CancelledError:
                return
        while cls._worker_running:
            try:
                await cls.reconcile_pending_payments()
            except Exception as e:
                logger.error(f"Error in reconciliation worker loop: {e}", exc_info=True)
            try:
                await asyncio.sleep(interval_seconds)
            except asyncio.CancelledError:
                break

    @classmethod
    def start_worker(cls, interval_seconds: int = 900, initial_delay_seconds: int = 0):
        if cls._worker_running:
            return
        cls._worker_running = True
        cls._worker_task = asyncio.create_task(cls._worker_loop(interval_seconds, initial_delay_seconds))
        logger.info(f"Payment Reconciliation Worker started with {interval_seconds}s cycle (initial delay {initial_delay_seconds}s).")

    @classmethod
    async def stop_worker(cls):
        cls._worker_running = False
        if cls._worker_task and not cls._worker_task.done():
            cls._worker_task.cancel()
            try:
                await cls._worker_task
            except asyncio.CancelledError:
                pass
        logger.info("Payment Reconciliation Worker stopped.")

