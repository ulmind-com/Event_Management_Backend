import json
import logging
from typing import Optional, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Header, Request, status
from pydantic import BaseModel, Field
from bson import ObjectId

from app.api.deps import get_current_user
from app.core.database import (
    booking_collection,
    event_collection,
    ticket_collection,
    competition_registration_collection,
    competition_collection
)
from app.schemas.booking import PaymentVerifyReq, BookingStatus, PaymentStatus
from app.api.routes.bookings import generate_tickets
from app.services.payment import PaymentService
from app.core.config import settings
from app.core.idempotency import IdempotencyManager
from app.services.payment_reconciliation import PaymentReconciliationService

router = APIRouter()
logger = logging.getLogger("eventora.payments_route")


class RazorpayVerifyReq(BaseModel):
    booking_id: Optional[str] = Field(None, description="Booking MongoDB ID or booking_reference")
    razorpay_order_id: str = Field(..., description="Razorpay Order ID")
    razorpay_payment_id: str = Field(..., description="Razorpay Payment ID")
    razorpay_signature: str = Field(..., description="Razorpay HMAC signature from checkout")


class RazorpayCreateOrderReq(BaseModel):
    booking_id: str = Field(..., description="Booking MongoDB ID or booking_reference")


@router.post("/verify-razorpay", status_code=status.HTTP_200_OK)
async def verify_razorpay_payment(
    req: RazorpayVerifyReq,
    bg_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_idempotency_key: Optional[str] = Header(None, alias="X-Idempotency-Key")
):
    """
    Authoritative, idempotent Razorpay payment signature verification endpoint.
    Executed inside multi-document ACID transactions with automated duplicate prevention.
    """
    clean_idem_key = (
        idempotency_key
        or x_idempotency_key
        or f"rzp_verify:{req.razorpay_order_id}:{req.razorpay_payment_id}"
    )
    user_email = current_user.get("email")

    # 1. Acquire Idempotency Lock or Replay Cached Result
    idem = await IdempotencyManager.acquire_or_replay(
        key=clean_idem_key,
        payload=req,
        user_email=user_email,
        endpoint="/api/payments/verify-razorpay"
    )
    if idem.is_replay:
        return idem.replay_response()

    # 2. Verify Razorpay cryptographic signature
    is_valid = PaymentService.verify_payment_signature(
        razorpay_order_id=req.razorpay_order_id,
        razorpay_payment_id=req.razorpay_payment_id,
        razorpay_signature=req.razorpay_signature
    )
    if not is_valid:
        logger.warning(f"Signature verification failed for payment {req.razorpay_payment_id}")
        await IdempotencyManager.fail(clean_idem_key, "Invalid Razorpay payment signature.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Razorpay payment signature. Payment verification failed."
        )

    try:
        # 3. Find booking or competition registration
        booking = None
        if req.booking_id:
            try:
                booking = await booking_collection.find_one({"_id": ObjectId(req.booking_id)})
            except Exception:
                pass

            if not booking:
                booking = await booking_collection.find_one({
                    "$or": [
                        {"booking_reference": req.booking_id},
                        {"_id": req.booking_id}
                    ]
                })

        # Fallback: Find booking by Razorpay provider order id
        if not booking and req.razorpay_order_id:
            booking = await booking_collection.find_one({"provider_order_id": req.razorpay_order_id})

        # Check competition registration fallback if not found in bookings
        clean_user_email = (user_email or "").strip().lower()
        if not booking and req.booking_id and (req.booking_id.startswith("CRG-") or ObjectId.is_valid(req.booking_id)):
            reg = await competition_registration_collection.find_one({
                "$or": [
                    {"registration_reference": req.booking_id},
                    {"_id": ObjectId(req.booking_id) if ObjectId.is_valid(req.booking_id) else None}
                ]
            })
            if reg:
                # Confirm competition registration transactionally (case-insensitive email match)
                reg_email = (reg.get("user_email") or "").strip().lower()
                if reg_email and clean_user_email and reg_email != clean_user_email and current_user.get("role") != "super_admin":
                    await IdempotencyManager.fail(clean_idem_key, "Unauthorized")
                    raise HTTPException(status_code=403, detail="Unauthorized")
                
                result = await PaymentReconciliationService.confirm_competition_registration_transactionally(
                    reg=reg,
                    payment_id=req.razorpay_payment_id,
                    order_id=req.razorpay_order_id,
                    source="CLIENT_VERIFICATION"
                )
                await IdempotencyManager.complete(clean_idem_key, result, status_code=200)
                return result

        # Competition registration fallback by provider_order_id
        if not booking and req.razorpay_order_id:
            reg = await competition_registration_collection.find_one({"provider_order_id": req.razorpay_order_id})
            if reg:
                reg_email = (reg.get("user_email") or "").strip().lower()
                if reg_email and clean_user_email and reg_email != clean_user_email and current_user.get("role") != "super_admin":
                    await IdempotencyManager.fail(clean_idem_key, "Unauthorized")
                    raise HTTPException(status_code=403, detail="Unauthorized")
                
                result = await PaymentReconciliationService.confirm_competition_registration_transactionally(
                    reg=reg,
                    payment_id=req.razorpay_payment_id,
                    order_id=req.razorpay_order_id,
                    source="CLIENT_VERIFICATION"
                )
                await IdempotencyManager.complete(clean_idem_key, result, status_code=200)
                return result

        if not booking:
            await IdempotencyManager.fail(clean_idem_key, "Booking not found")
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")

        # 4. Ownership check (case-insensitive email match)
        bkg_email = (booking.get("user_email") or "").strip().lower()
        if bkg_email and clean_user_email and bkg_email != clean_user_email and current_user.get("role") != "super_admin":
            await IdempotencyManager.fail(clean_idem_key, "Unauthorized booking payment verification")
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Unauthorized booking payment verification")

        # 5. Atomic multi-document transaction confirmation
        result = await PaymentReconciliationService.confirm_booking_transactionally(
            booking=booking,
            payment_id=req.razorpay_payment_id,
            order_id=req.razorpay_order_id,
            source="CLIENT_VERIFICATION"
        )

        await IdempotencyManager.complete(clean_idem_key, result, status_code=200)
        return result

    except HTTPException:
        await IdempotencyManager.fail(clean_idem_key, "HTTP Error during verification")
        raise
    except Exception as e:
        logger.error(f"Unexpected error during payment verification: {e}", exc_info=True)
        await IdempotencyManager.fail(clean_idem_key, str(e))
        raise HTTPException(
            status_code=500,
            detail="Transaction failed while confirming payment. Auto-recovery scheduled."
        )


@router.post("/create-order/{booking_id}", status_code=status.HTTP_200_OK)
async def create_razorpay_order_for_booking(
    booking_id: str,
    current_user: dict = Depends(get_current_user)
):
    """
    Creates or re-initiates a Razorpay order for an existing pending booking.
    """
    booking = None
    try:
        booking = await booking_collection.find_one({"_id": ObjectId(booking_id)})
    except Exception:
        pass

    if not booking:
        booking = await booking_collection.find_one({
            "$or": [
                {"booking_reference": booking_id},
                {"_id": booking_id}
            ]
        })

    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    user_email = current_user.get("email")
    if booking.get("user_email") != user_email and current_user.get("role") != "super_admin":
        raise HTTPException(status_code=403, detail="Unauthorized")

    if booking.get("payment_status") == PaymentStatus.PAID.value:
        raise HTTPException(status_code=400, detail="Booking is already paid.")

    payment_info = await PaymentService.initiate_payment(
        booking_reference=booking["booking_reference"],
        amount=booking.get("total_amount", 0.0),
        currency="INR",
        notes={
            "user_email": user_email,
            "booking_id": str(booking["_id"]),
            "provider_order_id": booking.get("provider_order_id")
        }
    )

    if payment_info.get("order_id"):
        await booking_collection.update_one(
            {"_id": booking["_id"]},
            {"$set": {"provider_order_id": payment_info["order_id"]}}
        )

    return payment_info


@router.get("/webhook", status_code=status.HTTP_200_OK)
@router.get("/razorpay/webhook", status_code=status.HTTP_200_OK)
async def razorpay_webhook_status():
    """
    Health check and status endpoint for the Razorpay Webhook.
    """
    return {
        "status": "active",
        "service": "razorpay-webhook",
        "message": "Razorpay webhook endpoint is ready and accepting POST events"
    }


@router.post("/webhook", status_code=status.HTTP_200_OK)
@router.post("/razorpay/webhook", status_code=status.HTTP_200_OK)
async def handle_razorpay_booking_webhook(
    request: Request,
    bg_tasks: BackgroundTasks,
    x_razorpay_signature: Optional[str] = Header(None)
):
    """
    Authoritative server-to-server webhook endpoint for Razorpay payment notifications.
    """
    raw_body = await request.body()
    signature = (
        x_razorpay_signature
        or request.headers.get("x-razorpay-signature")
        or request.headers.get("X-Razorpay-Signature")
        or request.headers.get("x-signature")
    )
    if not signature:
        raise HTTPException(status_code=400, detail="Missing X-Razorpay-Signature header")

    is_valid = PaymentService.verify_webhook_signature(raw_body, signature)
    if not is_valid:
        raise HTTPException(status_code=400, detail="Invalid Razorpay webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event = payload.get("event")
    event_id = payload.get("id") or payload.get("event_id")
    logger.info(f"Received Razorpay webhook event: {event} (ID: {event_id})")

    if event in ["payment.captured", "order.paid"]:
        payment_entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
        notes = payment_entity.get("notes", {})
        booking_ref = (
            notes.get("booking_reference")
            or notes.get("order_reference")
            or notes.get("order_number")
            or notes.get("registration_reference")
            or payment_entity.get("description")
        )
        payment_id = payment_entity.get("id")
        order_id = payment_entity.get("order_id")

        # 1. Deduplicate webhook event at database level
        should_process = await PaymentReconciliationService.record_and_deduplicate_webhook(
            event_id=event_id,
            event_type=event,
            payment_id=payment_id,
            order_id=order_id,
            payload=payload
        )
        if not should_process:
            return {"status": "DUPLICATE_WEBHOOK_ACKNOWLEDGED"}

        dedup_key = event_id or f"{event}:{order_id}:{payment_id}"

        if booking_ref:
            # 1. Check Competition Registration
            if booking_ref.startswith("CRG-") or notes.get("type") == "competition_registration":
                reg = await competition_registration_collection.find_one({"registration_reference": booking_ref})
                if reg:
                    await PaymentReconciliationService.confirm_competition_registration_transactionally(
                        reg=reg,
                        payment_id=payment_id,
                        order_id=order_id,
                        payment_provider="RAZORPAY",
                        source="WEBHOOK"
                    )
                    logger.info(f"Webhook transactionally confirmed paid competition registration {booking_ref}")

            # 2. Check General Activity / Course / Workshop Registration
            elif booking_ref.startswith("ORD_") or notes.get("type") == "activity_registration":
                from app.core.database import registration_collection
                from app.services.wallet_service import WalletService
                reg = await registration_collection.find_one({"order_reference": booking_ref})
                if reg and reg.get("status") != "CONFIRMED":
                    await registration_collection.update_one(
                        {"_id": reg["_id"]},
                        {"$set": {
                            "status": "CONFIRMED",
                            "payment_status": "PAID",
                            "payment_reference": payment_id,
                            "provider_order_id": order_id,
                            "payment_provider": "RAZORPAY"
                        }}
                    )
                    await WalletService.commit_reserved_coins(booking_ref)
                    logger.info(f"Webhook confirmed activity registration {booking_ref}")

            # 3. Check VIP Pass Bookings
            elif booking_ref.startswith("VIP-") or notes.get("type") == "vip_pass_booking":
                try:
                    from app.services.vip_service import VIPService
                    await VIPService.confirm_payment_and_issue_pass(
                        booking_reference=booking_ref,
                        payment_reference=payment_id,
                        provider_order_id=order_id,
                        amount_paid=float(payment_entity.get("amount", 0)) / 100.0,
                        currency=payment_entity.get("currency", "INR")
                    )
                    logger.info(f"Webhook confirmed VIP pass booking {booking_ref}")
                except Exception as e:
                    logger.error(f"Error confirming VIP pass booking {booking_ref} via webhook: {e}")

            # 4. Check Merchandise Orders
            elif booking_ref.startswith("MERCH-") or notes.get("type") == "merchandise_order":
                try:
                    from app.services.merchandise_service import MerchandiseService
                    await MerchandiseService.confirm_order_payment(
                        order_number=booking_ref,
                        payment_reference=payment_id,
                        provider_order_id=order_id,
                        amount=float(payment_entity.get("amount", 0)) / 100.0,
                        currency=payment_entity.get("currency", "INR"),
                        payment_provider="RAZORPAY"
                    )
                    logger.info(f"Webhook confirmed merchandise order {booking_ref}")
                except Exception as e:
                    logger.error(f"Error confirming merchandise order {booking_ref} via webhook: {e}")

            # 5. Check Event Ticket Bookings
            else:
                booking = await booking_collection.find_one({"booking_reference": booking_ref})
                if booking:
                    await PaymentReconciliationService.confirm_booking_transactionally(
                        booking=booking,
                        payment_id=payment_id,
                        order_id=order_id,
                        payment_provider="RAZORPAY",
                        source="WEBHOOK"
                    )
                    logger.info(f"Webhook transactionally confirmed ticket booking {booking_ref}")

        await PaymentReconciliationService.mark_webhook_completed(dedup_key)

    return {"status": "PROCESSED"}


@router.post("/reconcile-pending", status_code=status.HTTP_200_OK)
async def trigger_payment_reconciliation(
    current_user: dict = Depends(get_current_user)
):
    """
    On-demand payment reconciliation trigger.
    Inspects Razorpay status for pending orders and auto-recovers captured payments.
    """
    if current_user.get("role") != "super_admin":
        raise HTTPException(status_code=403, detail="Super Admin authorization required.")
    
    result = await PaymentReconciliationService.reconcile_pending_payments()
    return {
        "status": "COMPLETED",
        "result": result
    }


@router.post("/verify-mock/{booking_id}")
async def verify_payment_mock(
    booking_id: str,
    req: PaymentVerifyReq,
    bg_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user)
):
    """
    Mock endpoint to simulate a payment gateway webhook or client-side verify.
    Strictly disabled unless ENABLE_MOCK_PAYMENTS=true in a non-production, non-live environment.
    """
    import os
    mock_enabled = os.getenv("ENABLE_MOCK_PAYMENTS", "false").lower() in ("true", "1", "yes")
    is_live_prod = (
        settings.SENTRY_ENVIRONMENT.lower() in ("production", "prod", "staging")
        or (settings.RAZORPAY_KEY_ID or "").startswith("rzp_live_")
        or not mock_enabled
    )
    if is_live_prod:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Mock payment verification is disabled in live production.",
        )
    try:
        b_id = ObjectId(booking_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid booking ID")

    booking = await booking_collection.find_one({"_id": b_id})
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    if booking.get("payment_status") != PaymentStatus.PENDING.value:
        raise HTTPException(status_code=400, detail="Booking is not pending payment")

    if req.status == "success":
        await booking_collection.update_one(
            {"_id": b_id},
            {"$set": {
                "payment_status": PaymentStatus.PAID.value,
                "booking_status": BookingStatus.CONFIRMED.value,
                "payment_reference": req.transaction_id
            }}
        )
        if ObjectId.is_valid(booking.get("event_id")):
            await event_collection.update_one(
                {"_id": ObjectId(booking["event_id"])},
                {"$inc": {"registered_count": booking.get("quantity", 1)}}
            )
        bg_tasks.add_task(
            generate_tickets,
            str(b_id),
            booking["booking_reference"],
            booking["event_id"],
            booking.get("ticket_type", "PaidTicket"),
            booking["user_email"],
            booking.get("quantity", 1),
            booking.get("holder_names", []),
            payment_method=booking.get("payment_method", "ONLINE"),
            payment_status="PAID",
            category=booking.get("category"),
            seats=booking.get("seats", [])
        )
        return {"message": "Payment verified and booking confirmed"}
    else:
        await booking_collection.update_one(
            {"_id": b_id},
            {"$set": {
                "payment_status": PaymentStatus.FAILED.value,
                "booking_status": BookingStatus.CANCELLED.value
            }}
        )
        # Restore ticket inventory on failed payment
        if ObjectId.is_valid(booking.get("ticket_id")):
            await ticket_collection.update_one(
                {"_id": ObjectId(booking["ticket_id"])},
                {"$inc": {"available": booking.get("quantity", 1)}}
            )
        return {"message": "Payment failed, booking cancelled and inventory restored"}
