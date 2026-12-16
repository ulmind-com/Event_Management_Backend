from fastapi import APIRouter, Depends, HTTPException, Query, status
from typing import Optional, List, Dict, Any
from app.api.deps import get_current_user
from app.core.database import certificate_collection, reward_collection, coin_ledger_collection, coin_reward_lot_collection, user_collection
from app.services.wallet_service import WalletService
from app.services.referral_service import ReferralService
from app.schemas.referral import (
    ReferralAttributeRequest,
    DiscountQuoteRequest,
    ReserveDiscountRequest
)

router = APIRouter()

# --- Existing Endpoints (Preserved for 100% Backward Compatibility) ---

@router.get("/certificates")
async def get_my_certificates(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
):
    certs = await certificate_collection.find({"email": current_user["email"]}).skip(skip).limit(limit).to_list(length=limit)
    for c in certs:
        c["_id"] = str(c["_id"])
    return certs

@router.get("/coins")
async def get_my_coins(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
):
    """Coins query integrated with wallet service and immutable coin ledger."""
    email = current_user["email"]
    wallet = await WalletService.get_or_create_wallet(email)
    ledger_items = await coin_ledger_collection.find({"email": email}).sort("created_at", -1).skip(skip).limit(limit).to_list(length=limit)
    rewards = await reward_collection.find({"email": email}).skip(skip).limit(limit).to_list(length=limit)

    combined_history = []
    seen_ids = set()
    for l in ledger_items:
        l["_id"] = str(l["_id"])
        combined_history.append(l)
        seen_ids.add(l.get("transaction_id") or l["_id"])

    for r in rewards:
        r["_id"] = str(r["_id"])
        if r["_id"] not in seen_ids:
            if "direction" not in r:
                r["direction"] = "CREDIT"
            if "coin_amount" not in r:
                r["coin_amount"] = r.get("coins", 0)
            combined_history.append(r)

    # Sort descending by timestamp
    from datetime import datetime, timezone
    combined_history.sort(
        key=lambda x: x.get("created_at") or x.get("date") or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True
    )

    return {
        "total_coins": wallet.get("available_coins", 0),
        "available_coins": wallet.get("available_coins", 0),
        "total_earned_coins": wallet.get("total_earned_coins", 0),
        "total_redeemed_coins": wallet.get("total_redeemed_coins", 0),
        "history": combined_history
    }

# --- New Referral & Coin Wallet Endpoints ---

@router.get("/referral/validate")
async def validate_referral_code(code: str = Query(..., min_length=3, max_length=32)):
    """
    Public validation endpoint for referral codes.
    Allows unauthenticated visitors to verify an invitation link/code
    and previews the inviter name and welcome reward bonus.
    """
    config = await ReferralService.get_config()
    if not config.get("program_enabled", True):
        return {"valid": False, "reason": "Referral program is currently paused"}

    cleaned_code = code.strip().upper()
    referrer = await user_collection.find_one({"referral_code": cleaned_code})
    if not referrer:
        return {"valid": False, "reason": "Referral code not found"}

    raw_name = referrer.get("name") or "A Talent Member"
    first_name = raw_name.strip().split()[0] if raw_name else "A Member"

    welcome_coins = config.get("welcome_reward", {}).get("coins", 50) if config.get("welcome_reward", {}).get("enabled", True) else 0
    referrer_coins = config.get("referrer_reward", {}).get("coins", 100) if config.get("referrer_reward", {}).get("enabled", True) else 0
    coin_val = config.get("coin_valuation", {}).get("value_per_coin", 0.50)

    return {
        "valid": True,
        "referral_code": cleaned_code,
        "inviter_name": first_name,
        "inviter_full_name": raw_name,
        "inviter_photo": referrer.get("profile_photo"),
        "welcome_coins": welcome_coins,
        "referrer_coins": referrer_coins,
        "welcome_coins_value_inr": round(welcome_coins * coin_val, 2),
        "coin_value_rate": coin_val,
        "message": f"Join with {first_name}'s invite to earn {welcome_coins} free coins!"
    }

@router.post("/referral/attribute")
async def attribute_referral(payload: ReferralAttributeRequest, current_user: dict = Depends(get_current_user)):
    """
    Captures referral attribution for the current user.
    Enforces self-referral prevention and single-referrer rules.
    """
    user_email = current_user["email"]
    result = await ReferralService.attribute_referral(
        referred_email=user_email,
        referral_code=payload.referral_code,
        attribution_source="app_or_web"
    )
    if result.get("status") == "REJECTED":
        raise HTTPException(status_code=400, detail=result.get("reason", "Referral rejected"))
    return result

@router.get("/wallet")
async def get_user_wallet(current_user: dict = Depends(get_current_user)):
    """
    Authoritative user wallet summary with ledger-based balances,
    active valuation snapshot, upcoming expiry summary, and cash withdrawal restrictions.
    """
    user_email = current_user["email"]
    summary = await WalletService.get_wallet_summary(user_email)
    return summary

@router.get("/referral-profile")
async def get_referral_profile(current_user: dict = Depends(get_current_user)):
    """
    Returns user's unique referral code, personal referral link,
    referral stats (total, qualified, pending, rewards earned), and referral history.
    """
    user_email = current_user["email"]
    profile = await ReferralService.get_user_referral_profile(user_email)
    return profile

@router.get("/transactions")
async def get_my_transactions(
    limit: int = Query(50, ge=1, le=100),
    skip: int = Query(0, ge=0),
    current_user: dict = Depends(get_current_user)
):
    """Immutable coin ledger transaction history for authenticated user."""
    user_email = current_user["email"]
    query = {"email": user_email}
    total = await coin_ledger_collection.count_documents(query)
    cursor = coin_ledger_collection.find(query).sort("created_at", -1).skip(skip).limit(limit)
    items = await cursor.to_list(length=limit)
    for it in items:
        it["_id"] = str(it["_id"])
    return {"total": total, "limit": limit, "skip": skip, "transactions": items}

@router.get("/lots")
async def get_my_reward_lots(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
):
    """Returns individual unexpired reward lots with credited and expiry dates."""
    user_email = current_user["email"]
    lots = await coin_reward_lot_collection.find({
        "email": user_email,
        "is_expired": False,
        "remaining_coins": {"$gt": 0}
    }).sort("expires_at", 1).skip(skip).limit(limit).to_list(length=limit)
    for l in lots:
        l["_id"] = str(l["_id"])
    return lots

# --- Course & Workshop Discount Endpoints ---

@router.post("/calculate-discount")
async def calculate_discount(
    payload: DiscountQuoteRequest,
    current_user: dict = Depends(get_current_user)
):
    """
    Computes discount quote based on item price, user available coins,
    and Super Admin redemption rules (percentage and amount caps).
    """
    user_email = current_user["email"]
    quote = await WalletService.calculate_discount_quote(
        user_email=user_email,
        item_id=payload.item_id,
        item_type=payload.item_type,
        coins_to_use=payload.coins_to_use
    )
    if not quote.get("is_eligible") and quote.get("ineligible_reason"):
        return quote
    return quote

@router.post("/reserve-discount")
async def reserve_discount(
    payload: ReserveDiscountRequest,
    current_user: dict = Depends(get_current_user)
):
    """
    Atomically reserves unexpired coins during course/workshop checkout.
    """
    user_email = current_user["email"]
    result = await WalletService.reserve_coins_for_order(
        user_email=user_email,
        item_id=payload.item_id,
        item_type=payload.item_type,
        coins_to_reserve=payload.coins_to_reserve,
        order_reference=payload.order_reference
    )
    if not result.get("reserved"):
        raise HTTPException(status_code=400, detail=result.get("reason", "Could not reserve coins"))
    return result
