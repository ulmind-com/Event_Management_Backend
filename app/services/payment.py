import logging
import os
import hmac
import hashlib
import asyncio
from typing import Dict, Any, Optional
import razorpay
from app.core.config import settings

logger = logging.getLogger("eventora.payment")


class PaymentService:
    """
    Production-ready Razorpay payment gateway integration for Event Ticket Bookings.
    Reads credentials strictly from app.core.config.settings (sourced from .env).
    """

    @classmethod
    def get_client(cls) -> Optional[razorpay.Client]:
        """
        Initializes Razorpay client from environment settings.
        """
        key_id = getattr(settings, "RAZORPAY_KEY_ID", None)
        key_secret = getattr(settings, "RAZORPAY_KEY_SECRET", None)
        if key_id and key_secret:
            return razorpay.Client(auth=(key_id, key_secret))
        return None

    @classmethod
    async def initiate_payment(
        cls,
        booking_reference: str,
        amount: float,
        currency: str = "INR",
        notes: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Creates a real Razorpay Order.
        Amount is converted to paise (amount * 100).
        Returns checkout configuration for frontend Razorpay checkout popup.
        """
        key_id = getattr(settings, "RAZORPAY_KEY_ID", None)
        amount_paise = int(round(amount * 100))
        client = cls.get_client()

        order_notes = notes or {}
        order_notes["booking_reference"] = booking_reference
        order_notes["type"] = "ticket_booking"

        provider_order_id: Optional[str] = None
        status = "PENDING_CONFIGURATION"
        error_detail: Optional[str] = None

        if amount_paise < 100:
            logger.warning(f"Invalid Razorpay amount ({amount_paise} paise) for {booking_reference}")
            status = "ORDER_CREATION_FAILED"
            error_detail = "Minimum payable amount for online payment is ₹1.00."
        elif client and key_id:
            try:
                order_payload = {
                    "amount": amount_paise,
                    "currency": currency,
                    "receipt": booking_reference[:40],
                    "notes": order_notes
                }
                rzp_order = await asyncio.to_thread(client.order.create, data=order_payload)
                provider_order_id = rzp_order.get("id")
                status = "CREATED" if provider_order_id else "ORDER_CREATION_FAILED"
                logger.info(f"Created live Razorpay order {provider_order_id} for booking {booking_reference}")
            except Exception as e:
                logger.error(f"Live Razorpay order creation for {booking_reference} failed: {e}")
                provider_order_id = None
                status = "ORDER_CREATION_FAILED"
                error_detail = str(e)
        else:
            logger.warning("Razorpay credentials not configured in environment.")
            error_detail = "Razorpay credentials not configured on server."

        checkout_data = {
            "key": key_id,
            "amount": amount_paise,
            "currency": currency,
            "name": "UTI Event Ticket",
            "description": f"Ticket Booking - {booking_reference}",
            "order_id": provider_order_id,
            "prefill": {"email": notes.get("user_email", "") if notes else ""}
        }

        return {
            "provider": "RAZORPAY",
            "order_id": provider_order_id,
            "transaction_id": provider_order_id,
            "amount": amount,
            "amount_paise": amount_paise,
            "currency": currency,
            "status": status,
            "error": error_detail,
            "key_id": key_id,
            "checkout_data": checkout_data,
            "payment_url": f"https://api.razorpay.com/v1/checkout/{provider_order_id}" if provider_order_id else None
        }

    @classmethod
    def verify_payment_signature(
        cls,
        razorpay_order_id: str,
        razorpay_payment_id: str,
        razorpay_signature: str
    ) -> bool:
        """
        Cryptographically verifies Razorpay payment signature using HMAC SHA256.
        """
        client = cls.get_client()
        if not client:
            logger.error("Cannot verify payment signature: Razorpay credentials not configured.")
            return False

        try:
            params_dict = {
                "razorpay_order_id": razorpay_order_id,
                "razorpay_payment_id": razorpay_payment_id,
                "razorpay_signature": razorpay_signature
            }
            client.utility.verify_payment_signature(params_dict)
            logger.info(f"Razorpay signature verified successfully for payment {razorpay_payment_id}")
            return True
        except Exception as e:
            logger.error(f"Razorpay payment signature verification failed: {e}")
            return False

    @classmethod
    def verify_webhook_signature(cls, payload_body: bytes, signature_header: str) -> bool:
        """
        Verifies Razorpay Webhook signature using configured webhook secrets or key secret.
        """
        if not signature_header:
            return False

        candidates = []
        for sec in [
            getattr(settings, "RAZORPAY_WEBHOOK_SECRET", None),
            getattr(settings, "PAYMENT_WEBHOOK_SECRET", None),
            getattr(settings, "RAZORPAY_KEY_SECRET", None),
            os.getenv("RAZORPAY_WEBHOOK_SECRET"),
            os.getenv("PAYMENT_WEBHOOK_SECRET"),
            os.getenv("RAZORPAY_KEY_SECRET"),
        ]:
            if sec and sec not in candidates:
                candidates.append(sec)

        if not candidates:
            logger.error("Cannot verify webhook signature: No webhook or key secrets configured.")
            return False

        import hmac
        import hashlib

        body_str = payload_body.decode("utf-8") if isinstance(payload_body, bytes) else str(payload_body)
        body_bytes = payload_body if isinstance(payload_body, bytes) else str(payload_body).encode("utf-8")

        client = cls.get_client()

        for secret in candidates:
            # 1. Official Razorpay client utility
            if client:
                try:
                    client.utility.verify_webhook_signature(body_str, signature_header, secret)
                    return True
                except Exception:
                    pass

            # 2. Standard HMAC SHA-256 fallback
            try:
                expected = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
                if hmac.compare_digest(expected.strip(), signature_header.strip()):
                    return True
            except Exception:
                pass

        logger.error("Razorpay webhook signature verification failed with all candidate secrets.")
        return False

    @classmethod
    async def process_refund(cls, payment_id: str, amount: float, notes: Optional[Dict[str, Any]] = None) -> bool:
        """
        Processes a refund for a cancelled booking via Razorpay Refund API.
        """
        client = cls.get_client()
        if not client or not payment_id or payment_id.startswith("txn_mock"):
            logger.warning(f"Skipping live refund for unconfigured client or mock txn {payment_id}")
            return True

        try:
            amount_paise = int(round(amount * 100))
            refund_data = {
                "amount": amount_paise,
                "notes": notes or {}
            }
            res = client.payment.refund(payment_id, refund_data)
            logger.info(f"Razorpay refund created successfully: {res.get('id')} for payment {payment_id}")
            return True
        except Exception as e:
            logger.error(f"Failed to process Razorpay refund for payment {payment_id}: {e}")
            return False
