"""
app/services/competition_lifecycle.py
======================================
Authoritative production-grade service for Competition Registration Lifecycle
and deadline enforcement.

Ensures that whenever a competition registration is closed:
1. By explicit administrator action (registration_status == 'CLOSED' or is_registration_open == False)
2. By automated deadline expiration (current time > registration_deadline)
3. By scheduled opening window (current time < registration_start_date)
4. By maximum participant capacity exhaustion (registered_count >= max_participants)

Any attempt to register is strictly prevented across ALL registration endpoints,
and real-time status is queryable via public & admin APIs.
"""

from datetime import datetime, timezone, date, timedelta
from typing import Optional, Dict, Any, Tuple, List, Sequence
from bson import ObjectId
from fastapi import HTTPException
import logging
import re

logger = logging.getLogger(__name__)


def safe_object_id(id_str: Any) -> Optional[ObjectId]:
    """Safely converts a string or ObjectId to BSON ObjectId without raising exceptions."""
    if not id_str:
        return None
    if isinstance(id_str, ObjectId):
        return id_str
    try:
        return ObjectId(str(id_str).strip())
    except Exception:
        return None


def dedupe_id_variants(values: Sequence[Any]) -> List[Any]:
    """
    Deduplicates MongoDB ID candidates while preserving distinct BSON types
    (both `str` and `ObjectId` versions of the same hex ID remain present).
    """
    seen: Dict[Tuple[str, str], Any] = {}
    for val in values:
        if val is None or val == "":
            continue
        key = (type(val).__name__, str(val))
        if key not in seen:
            seen[key] = val
    return list(seen.values())


def parse_to_utc(val: Any) -> Optional[datetime]:
    """
    Safely converts strings (ISO, with or without Z/offset, common date formats),
    datetime objects, and date objects into a timezone-aware UTC datetime.
    Returns None if empty or unparseable.
    """
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc)
        return val.astimezone(timezone.utc)
    if isinstance(val, date):
        return datetime(val.year, val.month, val.day, 0, 0, 0, tzinfo=timezone.utc)
    if isinstance(val, (int, float)):
        try:
            return datetime.fromtimestamp(val, tz=timezone.utc)
        except Exception:
            return None
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned:
            return None
        # Try fromisoformat (handles ISO 8601 with +00:00 or Z)
        try:
            dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            pass

        # Fallback date formats
        formats = (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d",
            "%d-%m-%Y %H:%M:%S",
            "%d-%m-%Y %H:%M",
            "%d-%m-%Y",
            "%d/%m/%Y %H:%M:%S",
            "%d/%m/%Y",
            "%Y/%m/%d",
        )
        for fmt in formats:
            try:
                dt = datetime.strptime(cleaned, fmt)
                return dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue

    return None


def evaluate_competition_registration_status(
    comp: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Evaluates the real-time registration status of a competition.

    Returns a comprehensive status dictionary:
    {
        "can_register": bool,
        "is_registration_open": bool,
        "registration_status": "OPEN" | "CLOSED" | "UPCOMING" | "FULL",
        "reason": str,
        "registration_start_date": Optional[str],
        "registration_deadline": Optional[str],
        "registered_count": int,
        "max_participants": Optional[int],
        "is_published": bool,
    }
    """
    if not comp:
        return {
            "can_register": False,
            "is_registration_open": False,
            "registration_status": "CLOSED",
            "reason": "Competition does not exist.",
            "registration_start_date": None,
            "registration_deadline": None,
            "registered_count": 0,
            "max_participants": None,
            "is_published": False,
        }

    now_utc = now if (now and now.tzinfo) else datetime.now(timezone.utc)

    # 1. Published verification
    is_published = bool(
        comp.get("is_published") is True
        or str(comp.get("status", "")).strip().upper() == "PUBLISHED"
    )

    # 2. Extract and parse dates
    reg_start = parse_to_utc(
        comp.get("registration_start_date")
        or comp.get("reg_start_date")
        or comp.get("registration_start_at")
    )
    reg_deadline = parse_to_utc(
        comp.get("registration_deadline")
        or comp.get("registration_end_date")
        or comp.get("reg_end_date")
        or comp.get("registration_end_at")
        or comp.get("deadline")
    )
    end_date = parse_to_utc(comp.get("end_date"))

    # 3. Extract capacity
    max_participants = comp.get("max_participants") or comp.get("capacity")
    try:
        max_participants = int(max_participants) if max_participants is not None else None
    except (ValueError, TypeError):
        max_participants = None

    registered_count = comp.get("registered_count", 0)
    try:
        registered_count = int(registered_count or 0)
    except (ValueError, TypeError):
        registered_count = 0

    base_result = {
        "registration_start_date": reg_start.isoformat() if reg_start else None,
        "registration_deadline": reg_deadline.isoformat() if reg_deadline else None,
        "registered_count": registered_count,
        "max_participants": max_participants,
        "is_published": is_published,
    }

    # Rule A: Unpublished competition
    if not is_published:
        return {
            **base_result,
            "can_register": False,
            "is_registration_open": False,
            "registration_status": "CLOSED",
            "reason": "This competition is not published.",
        }

    # Rule B: Overall competition terminal status
    general_status = str(comp.get("status") or "").strip().upper()
    if general_status in ("CLOSED", "ENDED", "COMPLETED", "ARCHIVED", "CANCELLED"):
        return {
            **base_result,
            "can_register": False,
            "is_registration_open": False,
            "registration_status": "CLOSED",
            "reason": f"Registration is closed because the competition is {general_status.lower()}.",
        }

    # Rule B2: Multi-round tournament progression — Round 1 concluded / Stage 2+ underway
    curr_round = int(comp.get("current_round") or 1)
    r1_completed = bool(comp.get("round_1_completed") or curr_round > 1)
    if r1_completed:
        return {
            **base_result,
            "can_register": False,
            "is_registration_open": False,
            "registration_status": "CLOSED",
            "reason": f"Registration is closed because Round 1 has concluded. Stage {curr_round} is currently underway.",
        }

    # Rule C: Explicit administrative toggle (is_registration_open: False)
    if comp.get("is_registration_open") is False:
        return {
            **base_result,
            "can_register": False,
            "is_registration_open": False,
            "registration_status": "CLOSED",
            "reason": "Registration for this competition has been manually closed by administration.",
        }

    # Rule D: Explicit registration_status attribute ('CLOSED' or 'UPCOMING')
    explicit_reg_status = str(comp.get("registration_status") or "").strip().upper()
    if explicit_reg_status == "CLOSED":
        return {
            **base_result,
            "can_register": False,
            "is_registration_open": False,
            "registration_status": "CLOSED",
            "reason": "Registration for this competition is closed.",
        }

    # Rule E: Registration start date in the future (UPCOMING)
    if reg_start and now_utc < reg_start:
        formatted_start = reg_start.strftime("%d %b %Y, %H:%M UTC")
        return {
            **base_result,
            "can_register": False,
            "is_registration_open": False,
            "registration_status": "UPCOMING",
            "reason": f"Registration has not opened yet. Registration opens on {formatted_start}.",
        }

    if explicit_reg_status == "UPCOMING" and (not reg_start or now_utc < reg_start):
        return {
            **base_result,
            "can_register": False,
            "is_registration_open": False,
            "registration_status": "UPCOMING",
            "reason": "Registration for this competition has not opened yet.",
        }

    # Rule F: Registration deadline has passed
    if reg_deadline and now_utc >= reg_deadline:
        formatted_deadline = reg_deadline.strftime("%d %b %Y, %H:%M UTC")
        return {
            **base_result,
            "can_register": False,
            "is_registration_open": False,
            "registration_status": "CLOSED",
            "reason": f"Registration closed on {formatted_deadline}.",
        }

    # Rule G: Fallback to competition end date if no registration deadline was specified
    if not reg_deadline and end_date and now_utc >= end_date:
        formatted_end = end_date.strftime("%d %b %Y, %H:%M UTC")
        return {
            **base_result,
            "can_register": False,
            "is_registration_open": False,
            "registration_status": "CLOSED",
            "reason": f"Competition ended on {formatted_end}. Registration is closed.",
        }

    # Rule H: Participant capacity limit reached
    if max_participants is not None and max_participants > 0:
        if registered_count >= max_participants:
            return {
                **base_result,
                "can_register": False,
                "is_registration_open": False,
                "registration_status": "FULL",
                "reason": f"Registration closed: participant capacity limit ({max_participants}) has been reached.",
            }

    # Rule I: All checks passed -> Registration is OPEN
    return {
        **base_result,
        "can_register": True,
        "is_registration_open": True,
        "registration_status": "OPEN",
        "reason": "Registration is open.",
    }


def assert_registration_allowed(
    comp: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Enforces that registration is currently permitted for this competition.
    Raises HTTPException(status_code=400) if closed, full, or upcoming.
    Returns the evaluated status dict on success.
    """
    status_info = evaluate_competition_registration_status(comp, now=now)
    if not status_info["can_register"]:
        reason = status_info.get("reason") or "Registration for this competition is closed."
        logger.warning(
            f"Blocked registration attempt for competition '{comp.get('_id') if comp else None}': {reason}"
        )
        raise HTTPException(
            status_code=400,
            detail=reason,
        )
    return status_info


def ci_email_eq(email: str) -> Dict[str, Any]:
    """Case-insensitive exact email filter for MongoDB queries."""
    return {"$regex": f"^{re.escape(str(email or '').strip())}$", "$options": "i"}


def ci_email_in_query(emails: Sequence[str], field: str = "email") -> Dict[str, Any]:
    """Case-insensitive membership filter for MongoDB email lists."""
    lowered = sorted({e.strip().lower() for e in emails if isinstance(e, str) and e.strip()})
    if not lowered:
        return {field: {"$in": []}}
    return {"$expr": {"$in": [{"$toLower": {"$ifNull": [f"${field}", ""]}}, lowered]}}


def evaluate_submission_publish_eligibility(
    comp: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Enforces that submissions can only be published for public viewing and voting
    AFTER the competition's registration deadline has passed.
    """
    if not comp or not isinstance(comp, dict):
        return {
            "can_publish": False,
            "registration_deadline": None,
            "reason": "Competition not found.",
        }
    now_utc = now if (now and now.tzinfo) else datetime.now(timezone.utc)
    reg_deadline = parse_to_utc(
        comp.get("registration_deadline")
        or comp.get("registration_end_date")
        or comp.get("reg_end_date")
        or comp.get("registration_end_at")
    )
    if reg_deadline and now_utc < reg_deadline:
        return {
            "can_publish": False,
            "registration_deadline": reg_deadline.isoformat(),
            "reason": (
                f"Submissions can only be published after the registration deadline "
                f"({reg_deadline.isoformat()})."
            ),
        }
    return {
        "can_publish": True,
        "registration_deadline": reg_deadline.isoformat() if reg_deadline else None,
        "reason": "Registration deadline has passed; eligible to publish submissions.",
    }


def evaluate_voting_window(
    comp: Optional[Dict[str, Any]],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Evaluates whether public voting is currently open based on:
      - audience_voting_enabled & voting_status
      - voting_duration_days / voting_time counted from publish time (`submissions_published_at`)
      - voting_starts_at & voting_ends_at / voting_deadline
    """
    if not comp or not isinstance(comp, dict):
        return {
            "can_vote": False,
            "effective_voting_status": "CLOSED",
            "voting_duration_days": None,
            "voting_starts_at": None,
            "voting_ends_at": None,
            "voting_remaining_seconds": 0,
            "is_window_expired": False,
            "reason": "Competition not found.",
        }

    now_utc = now if (now and now.tzinfo) else datetime.now(timezone.utc)
    audience_enabled = bool(comp.get("audience_voting_enabled", False))
    raw_status = str(comp.get("voting_status") or ("OPEN" if audience_enabled else "CLOSED")).strip().upper()

    raw_days = comp.get("voting_duration_days")
    if raw_days is None:
        raw_days = comp.get("voting_time")
    v_days: Optional[float] = None
    if raw_days is not None and str(raw_days).strip() != "":
        try:
            v_days = float(raw_days)
        except (TypeError, ValueError):
            v_days = None

    published_at = parse_to_utc(comp.get("submissions_published_at"))
    starts_at = parse_to_utc(comp.get("voting_starts_at"))
    if starts_at is None and published_at is not None and v_days is not None and v_days > 0:
        starts_at = published_at

    ends_at = parse_to_utc(comp.get("voting_ends_at") or comp.get("voting_deadline"))
    if ends_at is None and starts_at is not None and v_days is not None and v_days > 0:
        ends_at = starts_at + timedelta(days=v_days)

    is_expired = bool(ends_at is not None and now_utc > ends_at)
    is_upcoming = bool(starts_at is not None and now_utc < starts_at)
    remaining_secs = int(max(0, (ends_at - now_utc).total_seconds())) if ends_at is not None else None

    if not audience_enabled:
        can_vote = False
        effective_status = "CLOSED"
        reason = "Audience voting is not enabled for this competition."
    elif raw_status != "OPEN":
        can_vote = False
        effective_status = raw_status
        reason = "Voting is currently closed."
    elif is_upcoming:
        can_vote = False
        effective_status = "UPCOMING"
        reason = f"Voting has not started yet. Opens at {starts_at.isoformat()}."
    elif is_expired:
        can_vote = False
        effective_status = "ENDED"
        reason = f"Voting window has ended ({ends_at.isoformat()})."
    else:
        can_vote = True
        effective_status = "OPEN"
        reason = "Voting is open."

    return {
        "can_vote": can_vote,
        "effective_voting_status": effective_status,
        "voting_duration_days": v_days,
        "voting_starts_at": starts_at.isoformat() if starts_at else None,
        "voting_ends_at": ends_at.isoformat() if ends_at else None,
        "voting_remaining_seconds": remaining_secs,
        "is_window_expired": is_expired,
        "reason": reason,
    }
