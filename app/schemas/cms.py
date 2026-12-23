from pydantic import BaseModel, HttpUrl, field_validator, model_validator
from typing import Optional, List, Dict, Any
from datetime import datetime
from urllib.parse import urlparse
import re

def check_no_fake_cloudinary(v: Optional[str]) -> Optional[str]:
    if v and isinstance(v, str):
        v_low = v.lower()
        if "res.cloudinary.com/demo" in v_low or "cloudinary.com/demo" in v_low:
            raise ValueError("Fake demo Cloudinary URLs are strictly prohibited.")
    return v

# ── Website Settings (Singleton) ──
class SocialMediaLinks(BaseModel):
    facebook: Optional[str] = None
    instagram: Optional[str] = None
    twitter: Optional[str] = None
    youtube: Optional[str] = None
    linkedin: Optional[str] = None


class VotingPowerSettings(BaseModel):
    voting_power_website: int = 1
    voting_power_mobile: int = 5
    voting_power_paid: int = 10

class WebsiteSettingsUpdate(BaseModel):
    brand_name: Optional[str] = None
    logo_url: Optional[str] = None
    favicon_url: Optional[str] = None
    tagline: Optional[str] = None
    homepage_title: Optional[str] = None
    homepage_description: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    office_address: Optional[str] = None
    support_url: Optional[str] = None
    privacy_policy_url: Optional[str] = None
    terms_url: Optional[str] = None
    social_media: Optional[SocialMediaLinks] = None
    featured_tiles: Optional[List[Dict[str, Any]]] = None
    homepage_stats: Optional[List[Dict[str, Any]]] = None
    competitions_section_title: Optional[str] = None
    competitions_section_label: Optional[str] = None
    competitions_section_link: Optional[str] = None
    live_stage_title: Optional[str] = None
    live_stage_label: Optional[str] = None
    gallery_section: Optional[Dict[str, Any]] = None
    homepage_sections: Optional[List[Dict[str, Any]]] = None
    user_login_image_url: Optional[str] = None
    admin_login_image_url: Optional[str] = None

    @field_validator("logo_url", "favicon_url", "user_login_image_url", "admin_login_image_url", mode="before")
    @classmethod
    def validate_cms_urls(cls, v):
        return check_no_fake_cloudinary(v)

# ── Homepage Section Manager ──
class HomepageSectionItem(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    category: str = "General"
    section_type: str = "builtin"  # builtin, custom_banner, custom_cards, custom_split_media, custom_cta, custom_rich_text, custom_video_embed
    is_enabled: bool = True
    display_order: int = 1
    badge: Optional[str] = None
    config: Optional[Dict[str, Any]] = None

class HomepageSectionsUpdateRequest(BaseModel):
    sections: List[HomepageSectionItem]

class CreateCustomSectionRequest(BaseModel):
    name: str
    section_type: str = "custom_banner"
    description: Optional[str] = None
    category: Optional[str] = "Custom Sections"
    badge: Optional[str] = "Custom"
    is_enabled: bool = True
    display_order: Optional[int] = None
    config: Dict[str, Any] = {}

class UpdateSectionItemRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    is_enabled: Optional[bool] = None
    display_order: Optional[int] = None
    badge: Optional[str] = None
    config: Optional[Dict[str, Any]] = None

# ── Events ──
class EventCategory(BaseModel):
    name: str
    price: float = 0.0
    capacity: Optional[int] = None
    description: Optional[str] = None

class ConnectWithUs(BaseModel):
    facebook: Optional[str] = None
    instagram: Optional[str] = None
    twitter: Optional[str] = None
    linkedin: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def normalize_social_aliases(cls, data: Any):
        if not isinstance(data, dict):
            return data
        out = dict(data)
        alias_map = {
            "facebook": ("facebook", "facebook_url", "fb", "fb_url"),
            "instagram": ("instagram", "instagram_url", "ig", "ig_url"),
            "twitter": ("twitter", "twitter_url", "x", "x_url"),
            "linkedin": ("linkedin", "linkedin_url", "linked_in"),
        }
        for canonical, aliases in alias_map.items():
            if out.get(canonical) is None:
                for al in aliases:
                    if al in out and out.get(al) is not None:
                        out[canonical] = out.get(al)
                        break
        return out

    @field_validator("facebook", "instagram", "twitter", "linkedin", mode="before")
    @classmethod
    def validate_social_url(cls, v: Any):
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("Social link must be a string URL.")
        cleaned = v.strip()
        if not cleaned:
            return None
        if cleaned.lower().startswith(("javascript:", "data:", "vbscript:")):
            raise ValueError("Invalid URL scheme.")
        if not cleaned.lower().startswith(("http://", "https://")):
            cleaned = f"https://{cleaned}"
        parsed = urlparse(cleaned)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or "." not in parsed.netloc:
            raise ValueError(f"Invalid social link URL: {v}")
        return cleaned


def _normalize_event_optional_fields(data: Any) -> Any:
    """Normalizes optional event info aliases and cash-on-venue toggle aliases."""
    if not isinstance(data, dict):
        return data
    out = dict(data)

    # 1. You Should Know (plain text)
    for k in ("you_should_know", "youShouldKnow", "you_should_know_text", "good_to_know"):
        if k in out:
            raw = out[k]
            if k != "you_should_know" and "you_should_know" not in out:
                out["you_should_know"] = raw
            break
    if isinstance(out.get("you_should_know"), str):
        s = out["you_should_know"].strip()
        out["you_should_know"] = s if s else None

    # 2. Terms & Conditions (plain text)
    for k in ("terms_and_conditions", "termsAndConditions", "terms", "tnc"):
        if k in out:
            raw = out[k]
            if k != "terms_and_conditions" and "terms_and_conditions" not in out:
                out["terms_and_conditions"] = raw
            break
    if isinstance(out.get("terms_and_conditions"), str):
        s = out["terms_and_conditions"].strip()
        out["terms_and_conditions"] = s if s else None

    # 3. Connect With Us (facebook, instagram, twitter, linkedin)
    if "connect_with_us" not in out:
        for k in ("connectWithUs", "social_links"):
            if k in out and out[k] is not None:
                out["connect_with_us"] = out[k]
                break
    flat_social = {}
    for canonical, aliases in (
        ("facebook", ("facebook_url", "facebook_link", "fb_url")),
        ("instagram", ("instagram_url", "instagram_link", "ig_url")),
        ("twitter", ("twitter_url", "twitter_link", "x_url")),
        ("linkedin", ("linkedin_url", "linkedin_link")),
    ):
        for al in aliases:
            if out.get(al) is not None and str(out.get(al)).strip():
                flat_social[canonical] = out.get(al)
                break
    if flat_social:
        existing_cwu = out.get("connect_with_us") if isinstance(out.get("connect_with_us"), dict) else {}
        merged_cwu = {**flat_social, **existing_cwu}
        out["connect_with_us"] = merged_cwu

    # 4. Cash on Venue ON/OFF toggle
    for k in (
        "cash_on_venue_enabled",
        "cash_on_venue",
        "allow_cash_on_venue",
        "is_cash_on_venue_enabled",
        "cash_payment_enabled",
        "cashOnVenue",
    ):
        if k in out and out[k] is not None:
            val = out[k]
            if isinstance(val, str):
                val = val.strip().lower() not in ("false", "0", "no", "off", "")
            else:
                val = bool(val)
            out["cash_on_venue_enabled"] = val
            break

    return out


def is_cash_on_venue_enabled(event: Optional[Dict[str, Any]]) -> bool:
    """
    Returns True if Cash on Venue is enabled for the event.
    Defaults to True for legacy events that predate the explicit toggle.
    """
    if not event or not isinstance(event, dict):
        return True
    for k in (
        "cash_on_venue_enabled",
        "cash_on_venue",
        "allow_cash_on_venue",
        "is_cash_on_venue_enabled",
        "cash_payment_enabled",
    ):
        if event.get(k) is not None:
            val = event[k]
            if isinstance(val, str):
                return val.strip().lower() not in ("false", "0", "no", "off", "")
            return bool(val)
    return True


def enrich_event_fields(event: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Ensures every event document exposes consistent optional fields & cash-on-venue toggle."""
    if not event or not isinstance(event, dict):
        return event

    if "you_should_know" not in event:
        event["you_should_know"] = None
    if "terms_and_conditions" not in event:
        event["terms_and_conditions"] = None

    raw_cwu = event.get("connect_with_us")
    if isinstance(raw_cwu, dict):
        event["connect_with_us"] = {
            "facebook": raw_cwu.get("facebook"),
            "instagram": raw_cwu.get("instagram"),
            "twitter": raw_cwu.get("twitter"),
            "linkedin": raw_cwu.get("linkedin"),
        }
    else:
        event["connect_with_us"] = {
            "facebook": None,
            "instagram": None,
            "twitter": None,
            "linkedin": None,
        }

    cash_flag = is_cash_on_venue_enabled(event)
    event["cash_on_venue_enabled"] = cash_flag
    event["cash_on_venue"] = cash_flag
    event["allow_cash_on_venue"] = cash_flag
    return event


class EventCreate(BaseModel):
    title: str
    description: str
    image_url: Optional[str] = None
    card_image_url: Optional[str] = None
    banner_url: Optional[str] = None
    banner_image_url: Optional[str] = None
    date: str
    time: Optional[str] = None
    venue: str
    capacity: int = 100
    price: float = 0.0
    category: Optional[str] = "General"
    categories: List[EventCategory] = []
    registration_deadline: Optional[str] = None
    event_status: str = "upcoming"  # upcoming, live, completed, cancelled
    is_published: bool = False
    is_visible: bool = True
    registration_enabled: bool = True
    is_offline: Optional[bool] = True
    event_mode: Optional[str] = "OFFLINE"
    ticket_enabled: bool = False
    display_order: int = 0
    you_should_know: Optional[str] = None
    connect_with_us: Optional[ConnectWithUs] = None
    terms_and_conditions: Optional[str] = None
    cash_on_venue_enabled: bool = True

    @model_validator(mode="before")
    @classmethod
    def normalize_optional_fields(cls, data: Any):
        return _normalize_event_optional_fields(data)

    @field_validator("image_url", "card_image_url", "banner_url", "banner_image_url", mode="before")
    @classmethod
    def validate_image_url(cls, v):
        return check_no_fake_cloudinary(v)

class EventUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None
    card_image_url: Optional[str] = None
    banner_url: Optional[str] = None
    banner_image_url: Optional[str] = None
    date: Optional[str] = None
    time: Optional[str] = None
    venue: Optional[str] = None
    capacity: Optional[int] = None
    price: Optional[float] = None
    category: Optional[str] = None
    categories: Optional[List[EventCategory]] = None
    registration_deadline: Optional[str] = None
    event_status: Optional[str] = None
    is_published: Optional[bool] = None
    is_visible: Optional[bool] = None
    registration_enabled: Optional[bool] = None
    is_offline: Optional[bool] = None
    event_mode: Optional[str] = None
    ticket_enabled: Optional[bool] = None
    display_order: Optional[int] = None
    you_should_know: Optional[str] = None
    connect_with_us: Optional[ConnectWithUs] = None
    terms_and_conditions: Optional[str] = None
    cash_on_venue_enabled: Optional[bool] = None

    @model_validator(mode="before")
    @classmethod
    def normalize_optional_fields(cls, data: Any):
        return _normalize_event_optional_fields(data)

    @field_validator("image_url", "card_image_url", "banner_url", "banner_image_url", mode="before")
    @classmethod
    def validate_image_url(cls, v):
        return check_no_fake_cloudinary(v)


class CashOnVenueToggle(BaseModel):
    cash_on_venue_enabled: bool

    @model_validator(mode="before")
    @classmethod
    def normalize_toggle(cls, data: Any):
        return _normalize_event_optional_fields(data)

# ── Live Events ──
class LiveEventCreate(BaseModel):
    title: str
    description: Optional[str] = None
    stream_url: str  # Private — only admin sees this
    public_url: Optional[str] = None  # Public embed/link
    start_time: str
    end_time: Optional[str] = None
    image_url: Optional[str] = None
    is_published: bool = False
    is_visible: bool = True
    display_order: int = 0

class LiveEventUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    stream_url: Optional[str] = None
    public_url: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    image_url: Optional[str] = None
    is_published: Optional[bool] = None
    is_visible: Optional[bool] = None
    display_order: Optional[int] = None

# ── Banners ──
class BannerCreate(BaseModel):
    title: str
    image_url: str  # desktop image (16:9)
    image_url_desktop: Optional[str] = None
    image_url_mobile: Optional[str] = None  # mobile image (9:16)
    mobile_image_url: Optional[str] = None
    description: Optional[str] = None
    sponsor_name: Optional[str] = None
    target_url: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    display_position: str = "homepage"
    display_order: int = 0
    is_published: bool = False
    is_visible: bool = True

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, v):
        return check_no_fake_cloudinary(v)

    @field_validator("image_url_desktop", "image_url_mobile", "mobile_image_url", mode="before")
    @classmethod
    def validate_optional_image_urls(cls, v):
        if not v:
            return v
        return check_no_fake_cloudinary(v)

class BannerUpdate(BaseModel):
    title: Optional[str] = None
    image_url: Optional[str] = None
    image_url_desktop: Optional[str] = None
    image_url_mobile: Optional[str] = None
    mobile_image_url: Optional[str] = None
    description: Optional[str] = None
    sponsor_name: Optional[str] = None
    target_url: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    display_position: Optional[str] = None
    display_order: Optional[int] = None
    is_published: Optional[bool] = None
    is_visible: Optional[bool] = None

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, v):
        if not v:
            return v
        return check_no_fake_cloudinary(v)

    @field_validator("image_url_desktop", "image_url_mobile", "mobile_image_url", mode="before")
    @classmethod
    def validate_optional_image_urls(cls, v):
        if not v:
            return v
        return check_no_fake_cloudinary(v)

# ── Testimonials ──
class TestimonialCreate(BaseModel):
    person_name: str
    role: Optional[str] = None
    profile_image: Optional[str] = None
    message: str
    is_approved: bool = False
    is_published: bool = False
    display_order: int = 0

    @field_validator("profile_image", mode="before")
    @classmethod
    def validate_profile_image(cls, v):
        return check_no_fake_cloudinary(v)

class TestimonialUpdate(BaseModel):
    person_name: Optional[str] = None
    role: Optional[str] = None
    profile_image: Optional[str] = None
    message: Optional[str] = None
    is_approved: Optional[bool] = None
    is_published: Optional[bool] = None
    display_order: Optional[int] = None

    @field_validator("profile_image", mode="before")
    @classmethod
    def validate_profile_image(cls, v):
        return check_no_fake_cloudinary(v)

# ── Courses / Workshops ──
class CourseCreate(BaseModel):
    title: str
    description: str
    thumbnail: Optional[str] = None
    instructor_name: str
    instructor_info: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    price: float = 0.0
    registration_start_at: datetime
    registration_end_at: datetime
    available_seats: int = 50
    course_type: str = "course"  # "course" or "workshop"
    is_published: bool = False
    is_visible: bool = True
    display_order: int = 0

    @field_validator("thumbnail", mode="before")
    @classmethod
    def validate_thumbnail(cls, v):
        return check_no_fake_cloudinary(v)

class CourseUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    thumbnail: Optional[str] = None
    instructor_name: Optional[str] = None
    instructor_info: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    price: Optional[float] = None
    registration_start_at: Optional[datetime] = None
    registration_end_at: Optional[datetime] = None
    available_seats: Optional[int] = None
    course_type: Optional[str] = None
    is_published: Optional[bool] = None
    is_visible: Optional[bool] = None
    display_order: Optional[int] = None

    @field_validator("thumbnail", mode="before")
    @classmethod
    def validate_thumbnail(cls, v):
        return check_no_fake_cloudinary(v)

# ── Tickets ──
class TicketCreate(BaseModel):
    event_id: str
    type: str = "general"  # general, vip, early_bird
    category: Optional[str] = None
    categories: Optional[List[Any]] = None
    price: float = 0.0
    total_quantity: int
    available: Optional[int] = None
    sale_start: Optional[str] = None
    sale_end: Optional[str] = None
    is_visible: bool = True
    display_order: int = 0

class TicketUpdate(BaseModel):
    type: Optional[str] = None
    category: Optional[str] = None
    categories: Optional[List[Any]] = None
    price: Optional[float] = None
    total_quantity: Optional[int] = None
    available: Optional[int] = None
    sale_start: Optional[str] = None
    sale_end: Optional[str] = None
    is_visible: Optional[bool] = None
    display_order: Optional[int] = None

# ── Contest / Voting Promotions ──
class ContestPromotionCreate(BaseModel):
    title: str
    description: Optional[str] = None
    image_url: Optional[str] = None
    competition_id: Optional[str] = None
    voting_start: Optional[str] = None
    voting_end: Optional[str] = None
    cta_text: str = "Vote Now"
    target_url: Optional[str] = None
    is_published: bool = False
    is_visible: bool = True
    display_order: int = 0

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, v):
        return check_no_fake_cloudinary(v)

class ContestPromotionUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None
    competition_id: Optional[str] = None
    voting_start: Optional[str] = None
    voting_end: Optional[str] = None
    cta_text: Optional[str] = None
    target_url: Optional[str] = None
    is_published: Optional[bool] = None
    is_visible: Optional[bool] = None
    display_order: Optional[int] = None

    @field_validator("image_url", mode="before")
    @classmethod
    def validate_image_url(cls, v):
        return check_no_fake_cloudinary(v)

# ── Mobile App Promotion (Singleton) ──
class AppPromotionUpdate(BaseModel):
    section_title: Optional[str] = None
    description: Optional[str] = None
    promotional_image: Optional[str] = None
    android_url: Optional[str] = None
    ios_url: Optional[str] = None
    cta_text: Optional[str] = None
    is_enabled: Optional[bool] = None
    is_published: Optional[bool] = None

    @field_validator("promotional_image", mode="before")
    @classmethod
    def validate_promotional_image(cls, v):
        return check_no_fake_cloudinary(v)
    display_order: Optional[int] = None

# ── Important Links ──
class ImportantLinkCreate(BaseModel):
    label: str
    url: str
    category: str = "general"  # footer, social, legal, general
    is_enabled: bool = True
    display_order: int = 0

class ImportantLinkUpdate(BaseModel):
    label: Optional[str] = None
    url: Optional[str] = None
    category: Optional[str] = None
    is_enabled: Optional[bool] = None
    display_order: Optional[int] = None

# ── Publish/Visibility Toggle ──
class PublishToggle(BaseModel):
    is_published: bool

class VisibilityToggle(BaseModel):
    is_visible: bool

class ReorderReq(BaseModel):
    display_order: int

class ApprovalToggle(BaseModel):
    is_approved: bool
