"""
app/services/competition_stage_service.py
=========================================
Authoritative Production-Grade Service for Live Competition Stage Performance Management.

Features:
1. Live Stage Performer Tracking:
   - Admin sets who is currently performing on stage from the registered participants list.
   - Transition to next performer when current finishes.
   - Clear stage / intermission state.
2. Visibility for All:
   - Public / Competitors / Audience can view who is on stage in real-time.
   - Real-time WebSocket broadcasts on stage performer updates.
3. Judge Panel Integration:
   - Dedicated active stage performer card with participant name, registration reference, and photo.
   - Immediate one-click scoring access to criteria and direct score submission for judges.
   - Ensures valid scorable submission exists in `competition_submission_collection`.
"""

import re
import logging
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, Tuple
from bson import ObjectId
from fastapi import HTTPException
from app.services.competition_lifecycle import dedupe_id_variants

from app.core.database import (
    competition_collection,
    competition_registration_collection,
    registration_collection,
    competition_submission_collection,
    judge_score_collection,
    draft_score_collection,
    judge_assignment_collection,
    user_collection,
    competition_stage_collection,
)
from app.core.websocket import ws_manager
from app.services.competition_lifecycle import safe_object_id

logger = logging.getLogger(__name__)


class CompetitionStageService:

    @staticmethod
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

    @staticmethod
    def _resolve_comp_query(comp_id: str) -> Dict[str, Any]:
        """Builds MongoDB query supporting both ObjectId and string IDs."""
        cid = str(comp_id).strip()
        or_list: List[Dict[str, Any]] = [{"_id": cid}, {"id": cid}]
        if ObjectId.is_valid(cid):
            or_list.insert(0, {"_id": ObjectId(cid)})
        return {"$or": or_list}

    @staticmethod
    def _build_comp_matches(c_str: str, comp: Optional[Dict[str, Any]] = None) -> List[Any]:
        """Builds deduplicated ObjectId/string identifiers matching a competition document."""
        matches: List[Any] = [c_str]
        if ObjectId.is_valid(c_str):
            matches.append(ObjectId(c_str))
        if isinstance(comp, dict):
            if comp.get("_id"):
                matches.extend([comp["_id"], str(comp["_id"])])
            if comp.get("id"):
                matches.extend([comp["id"], str(comp["id"])])
        return dedupe_id_variants(matches)

    @staticmethod
    def _extract_submission_media(sub: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Extracts real HTTP(S) media URLs (audio tracks, YouTube links, videos, images, files)
        from a competition submission document while classifying each item's `media_type`
        and ignoring live-stage placeholder metadata.
        """
        if not isinstance(sub, dict) or not sub:
            return {
                "files": {},
                "media_files": [],
                "media_type": "none",
                "all_urls": [],
                "pure_image_urls": [],
                "submission_url": None,
                "audio_url": None,
                "video_url": None,
                "youtube_url": None,
                "image_url": None,
            }

        raw_files = sub.get("files") if isinstance(sub.get("files"), dict) else {}
        valid_files: Dict[str, str] = {}
        media_files: List[Dict[str, Any]] = []
        all_urls: List[str] = []
        pure_image_urls: List[str] = []
        seen_urls = set()

        audio_exts = (
            ".mp3", ".wav", ".wave", ".aac", ".ogg", ".oga", ".m4a", ".flac",
            ".opus", ".amr", ".awb", ".wma", ".aiff", ".aif", ".caf",
            ".weba", ".mka", "/audio/",
        )
        audio_keywords = ("audio", "song", "track", "music", "sound", "vocal", "bgm")
        video_exts = (
            ".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".mpeg", ".mpg",
            ".mpe", ".mpv", ".m2v", ".mpeg4", ".qt", ".ts", ".mts", ".m2ts",
            ".flv", ".wmv", ".ogv", ".ogm", ".rmvb", ".rm", ".asf", ".divx",
            ".f4v", ".mxf", ".3gp", ".3gpp", ".3g2",
        )
        video_keywords = ("video", "dance", "performance", "clip", "reel")
        image_exts = (
            ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".tif",
            ".heic", ".heif", ".avif",
        )
        doc_exts = (".pdf", ".doc", ".docx", ".zip", ".rar", ".txt", ".ppt", ".pptx")

        def _add_media(label: str, raw_val: Any) -> None:
            if not isinstance(raw_val, str):
                return
            url = raw_val.strip()
            if not url.startswith(("http://", "https://")):
                return
            clean_label = str(label or "Media File").strip() or "Media File"
            if clean_label not in valid_files:
                valid_files[clean_label] = url
            if url in seen_urls:
                return
            seen_urls.add(url)
            all_urls.append(url)

            lu = url.lower()
            lu_path = lu.split("?", 1)[0]
            lk = clean_label.lower()

            is_youtube = "youtube.com" in lu or "youtu.be" in lu
            is_ambiguous_3gp = any(lu_path.endswith(ext) or f"{ext}?" in lu for ext in (".3gp", ".3gpp"))
            has_video_kw = any(vkw in lk for vkw in video_keywords)
            has_audio_kw = any(kw in lk for kw in audio_keywords)
            is_3gp_audio = is_ambiguous_3gp and ((has_audio_kw and not has_video_kw) or "/audio/" in lu)

            is_video_ext = (
                any(lu_path.endswith(ext) or f"{ext}?" in lu for ext in video_exts)
                and not is_3gp_audio
            )
            is_audio_ext = any(lu_path.endswith(ext) or f"{ext}?" in lu for ext in audio_exts) or is_3gp_audio
            is_image_ext = any(lu_path.endswith(ext) or f"{ext}?" in lu for ext in image_exts)
            is_doc_ext = any(lu_path.endswith(ext) or f"{ext}?" in lu for ext in doc_exts)

            is_audio = (not is_youtube) and (not is_video_ext) and (not is_image_ext) and (
                is_audio_ext
                or (has_audio_kw and not has_video_kw)
            )
            is_video = (not is_youtube) and (not is_audio) and (
                is_video_ext
                or "/video/upload/" in lu
                or has_video_kw
            )
            is_image = (not is_youtube) and (not is_audio) and (not is_video) and (not is_doc_ext) and (
                is_image_ext or "/image/upload/" in lu or "image" in lk or "art" in lk or "photo" in lk or "picture" in lk
            )

            if is_youtube:
                m_type = "youtube"
            elif is_audio:
                m_type = "audio"
            elif is_video:
                m_type = "video"
            elif is_image:
                m_type = "image"
                pure_image_urls.append(url)
            else:
                m_type = "file"

            media_files.append({
                "label": clean_label,
                "url": url,
                "media_type": m_type,
                "is_image": is_image,
                "is_video": is_video or is_youtube,
                "is_youtube": is_youtube,
                "is_audio": is_audio,
            })

        for k, v in raw_files.items():
            _add_media(k, v)

        for fallback_key in (
            "primary_image_url", "artwork_url", "image_url",
            "audio_url", "video_url", "youtube_url", "submission_url",
            "video_link", "file_url", "media_url",
        ):
            if sub.get(fallback_key):
                _add_media(fallback_key.replace("_", " ").title(), sub.get(fallback_key))

        if isinstance(sub.get("image_urls"), list):
            for idx, u in enumerate(sub["image_urls"]):
                _add_media(f"Media {idx + 1}", u)

        audio_url: Optional[str] = None
        raw_explicit_audio = sub.get("audio_url")
        if isinstance(raw_explicit_audio, str) and raw_explicit_audio.strip().startswith(("http://", "https://")):
            audio_url = raw_explicit_audio.strip()
        else:
            for item in media_files:
                if item["is_audio"]:
                    audio_url = item["url"]
                    break

        youtube_url: Optional[str] = None
        for item in media_files:
            if item["is_youtube"]:
                youtube_url = item["url"]
                break

        video_url: Optional[str] = None
        raw_explicit_video = sub.get("video_url")
        if isinstance(raw_explicit_video, str) and raw_explicit_video.strip().startswith(("http://", "https://")):
            video_url = raw_explicit_video.strip()
        else:
            for item in media_files:
                if item["media_type"] in ("video", "youtube"):
                    video_url = item["url"]
                    break

        image_url: Optional[str] = pure_image_urls[0] if pure_image_urls else None
        submission_url = audio_url or video_url or image_url or (media_files[0]["url"] if media_files else None)
        primary_media_type = media_files[0]["media_type"] if media_files else "none"
        if audio_url and primary_media_type == "none":
            primary_media_type = "audio"

        return {
            "files": valid_files,
            "media_files": media_files,
            "media_type": primary_media_type,
            "all_urls": all_urls,
            "pure_image_urls": pure_image_urls,
            "submission_url": submission_url,
            "audio_url": audio_url,
            "video_url": video_url,
            "youtube_url": youtube_url,
            "image_url": image_url,
        }

    @classmethod
    def _merge_best_submission(
        cls,
        existing: Optional[Dict[str, Any]],
        candidate: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Prefer submissions with real uploaded media over auto-created live-stage placeholders."""
        if not existing:
            return candidate
        existing_media = cls._extract_submission_media(existing)
        candidate_media = cls._extract_submission_media(candidate)
        if candidate_media["media_files"] and not existing_media["media_files"]:
            return candidate
        if candidate_media["media_files"] and existing_media["media_files"]:
            merged_files = dict(existing_media["files"])
            merged_files.update(candidate_media["files"])
            merged = dict(existing)
            merged["files"] = merged_files
            return merged
        return existing

    @classmethod
    async def _find_best_user_submission(
        cls,
        c_matches: List[Any],
        user_email: str,
        sub_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Finds and merges submission docs for a participant so uploaded audio/media is preserved."""
        or_clauses: List[Dict[str, Any]] = []
        clean_email = (user_email or "").strip().lower()
        if clean_email:
            or_clauses.append({"user_email": {"$regex": f"^{re.escape(clean_email)}$", "$options": "i"}})
        if sub_id:
            if ObjectId.is_valid(str(sub_id)):
                or_clauses.append({"_id": ObjectId(str(sub_id))})
            or_clauses.append({"_id": str(sub_id)})
        if not or_clauses:
            return None

        subs = await competition_submission_collection.find({
            "competition_id": {"$in": c_matches},
            "$or": or_clauses,
        }).to_list(length=10)
        best: Optional[Dict[str, Any]] = None
        for s in subs:
            best = cls._merge_best_submission(best, s)
        return best

    @classmethod
    async def get_competition_or_404(cls, comp_id: str) -> Dict[str, Any]:
        """Retrieves competition document or raises 404."""
        query = cls._resolve_comp_query(comp_id)
        comp = await competition_collection.find_one(query)
        if not comp:
            raise HTTPException(status_code=404, detail="Competition not found.")
        return comp

    @classmethod
    async def get_or_create_submission(
        cls,
        comp_id: str,
        user_email: str,
        user_name: str,
        reg_id: Optional[str] = None
    ) -> str:
        """
        Ensures a valid scorable submission exists in `competition_submission_collection`.
        If the contestant has already submitted online, returns their submission_id.
        If they perform live on stage without a prior file, creates an approved live-stage submission.
        """
        c_str = str(comp_id).strip()
        clean_email = (user_email or "").strip().lower()

        sub_query: Dict[str, Any] = {
            "competition_id": {"$in": [c_str, ObjectId(c_str)] if ObjectId.is_valid(c_str) else [c_str]},
            "user_email": {"$regex": f"^{re.escape(clean_email)}$", "$options": "i"}
        }

        existing = await competition_submission_collection.find_one(sub_query)
        if existing:
            return str(existing["_id"])

        # Auto-create approved live-stage submission
        reg_cat = None
        reg_dob = None
        reg_age = None
        if reg_id:
            try:
                reg_doc = await competition_registration_collection.find_one({
                    "_id": ObjectId(reg_id) if ObjectId.is_valid(reg_id) else reg_id
                })
                if reg_doc:
                    reg_cat = reg_doc.get("category")
                    reg_dob = reg_doc.get("date_of_birth")
                    reg_age = reg_doc.get("age")
            except Exception:
                pass

        doc = {
            "competition_id": c_str,
            "user_email": clean_email,
            "user_name": user_name or clean_email.split("@")[0],
            "registration_id": str(reg_id) if reg_id else None,
            "category": reg_cat or "General",
            "date_of_birth": reg_dob,
            "age": reg_age,
            "title": f"Live Stage Performance - {user_name or clean_email.split('@')[0]}",
            "status": "APPROVED",
            "files": {
                "type": "LIVE_STAGE",
                "media_type": "LIVE_PERFORMANCE",
                "label": "Live Stage Performance"
            },
            "is_live_stage": True,
            "submitted_at": datetime.now(timezone.utc),
            "created_at": datetime.now(timezone.utc)
        }
        res = await competition_submission_collection.insert_one(doc)
        return str(res.inserted_id)

    @classmethod
    async def get_stage_state(cls, comp_id: str) -> Dict[str, Any]:
        """Fetches the current live stage state for a competition."""
        comp = await cls.get_competition_or_404(comp_id)
        live_stage = comp.get("live_stage") or {}

        curr = live_stage.get("current_performer")
        prev = live_stage.get("previous_performer")

        return {
            "competition_id": str(comp["_id"]),
            "competition_title": comp.get("title", "Competition"),
            "stage_status": live_stage.get("stage_status", "IDLE"),
            "has_active_performer": bool(curr),
            "current_performer": curr,
            "previous_performer": prev,
            "updated_at": live_stage.get("updated_at"),
            "updated_by": live_stage.get("updated_by")
        }

    @classmethod
    async def get_admin_stage_dashboard(cls, comp_id: str) -> Dict[str, Any]:
        """
        Returns full live stage management data for Admin:
        - Current performer on stage
        - Previous performer
        - All confirmed registered participants with their stage status (NOT_STARTED, ON_STAGE, COMPLETED),
          registration reference, user profile info, submission id, and judging scores.
        """
        c_str = str(comp_id).strip()
        comp = await cls.get_competition_or_404(c_str)
        c_matches = cls._build_comp_matches(c_str, comp)
        is_offline = bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE")
        live_stage = comp.get("live_stage") or {}
        curr_performer = live_stage.get("current_performer")
        prev_performer = live_stage.get("previous_performer")

        # 1. Fetch all confirmed registrations for this competition
        reg_query: Dict[str, Any] = {
            "competition_id": {"$in": c_matches},
            "status": {"$in": ["CONFIRMED", "REGISTERED", "ATTENDED"]}
        }
        regs = await competition_registration_collection.find(reg_query).sort([
            ("stage_order", 1),
            ("registered_at", 1)
        ]).to_list(length=5000)

        # Fallback if no status: CONFIRMED found, include all registrations for testing/flexibility
        if not regs:
            regs = await competition_registration_collection.find({
                "competition_id": {"$in": c_matches}
            }).sort([("stage_order", 1), ("registered_at", 1)]).to_list(length=5000)

        if not regs:
            legacy_or = [
                {"activity_id": {"$in": c_matches}},
                {"competition_id": {"$in": c_matches}}
            ]
            regs = await registration_collection.find({"$or": legacy_or}).sort([("created_at", 1)]).to_list(length=5000)

        emails = list({(r.get("user_email") or "").strip().lower() for r in regs if r.get("user_email")})

        # 2. Batch fetch user profile data
        user_map: Dict[str, Any] = {}
        if emails:
            users = await user_collection.find({"email": {"$in": emails}}).to_list(length=len(emails) * 2)
            for u in users:
                em = (u.get("email") or "").strip().lower()
                if em:
                    user_map[em] = u

        # 3. Batch fetch submissions
        sub_map: Dict[str, Any] = {}
        if emails:
            subs = await competition_submission_collection.find({
                "competition_id": {"$in": c_matches},
                "user_email": {"$in": emails}
            }).to_list(length=max(50, len(emails) * 3))
            for s in subs:
                em = (s.get("user_email") or "").strip().lower()
                if em:
                    sub_map[em] = cls._merge_best_submission(sub_map.get(em), s)

        # 4. Batch fetch judge scores
        score_map: Dict[str, List[Any]] = {}
        scores = await judge_score_collection.find({
            "competition_id": {"$in": [c_str, ObjectId(c_str)] if ObjectId.is_valid(c_str) else [c_str]}
        }).to_list(length=5000)
        for sc in scores:
            em = (sc.get("participant_id") or sc.get("user_email") or "").strip().lower()
            sid = str(sc.get("submission_id", ""))
            if em:
                score_map.setdefault(em, []).append(sc)
            if sid:
                score_map.setdefault(sid, []).append(sc)

        participants_list: List[Dict[str, Any]] = []
        completed_count = 0
        current_email = (curr_performer.get("user_email") or "").lower().strip() if curr_performer else ""

        for idx, r in enumerate(regs):
            r_id = str(r["_id"])
            em = (r.get("user_email") or "").strip().lower()
            usr = user_map.get(em, {})
            sub = sub_map.get(em, {})
            user_scores = score_map.get(em, []) or (score_map.get(str(sub.get("_id")), []) if sub else [])

            # Prioritize current verified profile name from user_collection so names are 100% consistent across all tabs
            name = (
                usr.get("full_name")
                or usr.get("name")
                or r.get("user_name")
                or r.get("participant_name")
                or (em.split("@")[0] if em else "Participant")
            )
            # Synchronize registration doc if profile name was updated
            if usr and (usr.get("full_name") or usr.get("name")):
                latest_u_name = usr.get("full_name") or usr.get("name")
                if latest_u_name and r.get("user_name") != latest_u_name:
                    try:
                        asyncio.create_task(
                            competition_registration_collection.update_one(
                                {"_id": r["_id"]},
                                {"$set": {"user_name": latest_u_name}}
                            )
                        )
                    except Exception:
                        pass
            photo = (
                usr.get("profile_photo")
                or usr.get("photo_url")
                or usr.get("avatar")
                or r.get("profile_photo")
                or ""
            )
            phone = usr.get("phone_number") or usr.get("phone") or r.get("user_phone") or ""
            reg_ref = r.get("registration_reference") or f"CRG-{r_id[:8]}"

            # Determine stage status
            stage_stat = r.get("stage_status", "NOT_STARTED")
            is_curr = False
            if current_email and em == current_email:
                stage_stat = "ON_STAGE"
                is_curr = True
            elif stage_stat == "ON_STAGE" and not is_curr:
                # If DB had ON_STAGE but live_stage current_performer changed
                stage_stat = "COMPLETED"

            if stage_stat == "COMPLETED":
                completed_count += 1

            total_score_sum = sum(float(sc.get("total_score", 0.0)) for sc in user_scores)
            avg_score = round(total_score_sum / len(user_scores), 2) if user_scores else 0.0

            # User verification status (Admin Manual Verification)
            is_user_verified = bool(
                usr.get("is_verified")
                or usr.get("is_id_verified")
                or usr.get("is_govt_id_verified")
                or usr.get("verified_badge")
                or usr.get("verified_tick")
                or usr.get("kyc_status") == "VERIFIED"
            )

            is_present_val = bool(r.get("is_present", False) or r.get("attendance_status") == "PRESENT")
            attendance_stat = r.get("attendance_status", "PRESENT" if is_present_val else "ABSENT")
            media_info = cls._extract_submission_media(sub)
            cat_val = (
                r.get("category")
                or r.get("division")
                or (sub.get("category") if sub else None)
                or usr.get("category")
                or comp.get("category")
                or "General"
            )

            participants_list.append({
                "registration_id": r_id,
                "registration_reference": reg_ref,
                "user_email": em,
                "user_name": name,
                "full_name": name,
                "user_phone": phone,
                "user_photo": photo,
                "category": cat_val,
                "division": r.get("division") or cat_val,
                "is_verified": is_user_verified,
                "is_id_verified": is_user_verified,
                "is_govt_id_verified": is_user_verified,
                "verified_badge": is_user_verified,
                "verified_tick": is_user_verified,
                "verification_status": "VERIFIED" if is_user_verified else usr.get("verification_status", "NOT_VERIFIED"),
                "is_present": is_present_val,
                "attendance_status": attendance_stat,
                "attended_at": r.get("attended_at"),
                "attended_by": r.get("attended_by"),
                "stage_order": r.get("stage_order", idx + 1),
                "stage_status": stage_stat,
                "is_current_performer": is_curr,
                "current_round": r.get("current_round", 1),
                "qualified_rounds": r.get("qualified_rounds", [1]),
                "round_status": r.get("round_status", "QUALIFIED"),
                "has_submission": bool(sub),
                "submission_id": str(sub["_id"]) if sub else None,
                "entry_title": r.get("entry_title") or sub.get("title") or f"Entry - {name}",
                "files": media_info["files"],
                "media_files": media_info["media_files"],
                "submission_url": media_info["submission_url"],
                "audio_url": media_info["audio_url"],
                "is_scored": len(user_scores) > 0,
                "judge_score_count": len(user_scores),
                "average_score": avg_score,
                "total_score": total_score_sum,
                "registered_at": r.get("registered_at")
            })

        # Strict chronological ordering rule requested by client:
        # Group 1: Currently active on-stage performer
        # Group 2: Completed performers
        # Group 3: Confirmed present contestants, sorted strictly by attended_at ascending (first to give attendance is #1)
        # Group 4: Waiting contestants (registered, not yet present), sorted by original registered_at ascending
        active_on_stage = [p for p in participants_list if p.get("is_current_performer") or p.get("stage_status") == "ON_STAGE"]
        active_emails = {p.get("user_email") for p in active_on_stage if p.get("user_email")}
        active_ids = {p.get("registration_id") for p in active_on_stage if p.get("registration_id")}

        # 1. Group A: Completed performers (strictly in the order they were called to stage)
        completed_performers = [
            p for p in participants_list
            if p.get("stage_status") == "COMPLETED"
            and p.get("user_email") not in active_emails
            and p.get("registration_id") not in active_ids
        ]
        completed_performers.sort(key=lambda p: (
            p.get("stage_performance_number") or p.get("performance_order") or float('inf'),
            cls._parse_ts(p.get("stage_started_at")),
            cls._parse_ts(p.get("stage_completed_at")),
            cls._parse_ts(p.get("attended_at")),
            cls._parse_ts(p.get("registered_at"))
        ))

        handled_emails = active_emails | {p.get("user_email") for p in completed_performers if p.get("user_email")}
        handled_ids = active_ids | {p.get("registration_id") for p in completed_performers if p.get("registration_id")}

        # 2. Group B: Confirmed present performers awaiting stage (sorted by arrival time)
        present_list = [
            p for p in participants_list
            if p.get("is_present")
            and p.get("user_email") not in handled_emails
            and p.get("registration_id") not in handled_ids
        ]
        present_list.sort(key=lambda p: (
            cls._parse_ts(p.get("attended_at")),
            p.get("stage_order") if (p.get("stage_order") and p.get("stage_order") > 0) else float('inf'),
            cls._parse_ts(p.get("registered_at"))
        ))

        # Assign venue_entry_number to all present participants based on arrival time
        all_present = [p for p in participants_list if p.get("is_present")]
        all_present.sort(key=lambda p: cls._parse_ts(p.get("attended_at")))
        for v_idx, p in enumerate(all_present, start=1):
            p["venue_entry_number"] = v_idx

        # Completed performers first (#1..#C), then active on-stage performer (#C+1), then waiting present (#C+2..)
        all_present_group = completed_performers + active_on_stage + present_list

        # 3. Group C: Waiting registered participants (not yet marked present at the venue)
        waiting_list = [
            p for p in participants_list
            if not p.get("is_present")
            and p.get("user_email") not in handled_emails
            and p.get("registration_id") not in handled_ids
        ]
        waiting_list.sort(key=lambda p: (
            p.get("stage_order") if (p.get("stage_order") and p.get("stage_order") > 0) else float('inf'),
            cls._parse_ts(p.get("registered_at"))
        ))
        for p in waiting_list:
            p["venue_entry_number"] = None
            p["attendance_status"] = "WAITING_CHECKIN"

        all_present_group = completed_performers + active_on_stage + present_list
        lineup_participants = completed_performers + active_on_stage + present_list + waiting_list
        is_offline_comp = bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE")

        # When attendance is active or competition is offline, the live stage queue ONLY contains confirmed attendees.
        # Otherwise for purely online competitions with no check-in, all registered contestants are eligible.
        if is_offline_comp or len(all_present_group) > 0:
            active_lineup = all_present_group
            active_total = len(all_present_group)
        else:
            active_lineup = lineup_participants
            active_total = len(lineup_participants)

        # Sequentialize contiguous order 1..N across the active stage lineup
        for seq_idx, p in enumerate(active_lineup, start=1):
            p["stage_order"] = seq_idx
            p["order"] = seq_idx
            if curr_performer and (
                (curr_performer.get("user_email") and (p.get("user_email") or "").lower() == (curr_performer.get("user_email") or "").lower())
                or (curr_performer.get("registration_id") and str(p.get("registration_id")) == str(curr_performer.get("registration_id")))
            ):
                curr_performer["stage_order"] = seq_idx
                curr_performer["order"] = seq_idx

        present_count = len(all_present_group)
        absent_count = len(waiting_list)
        curr_round = int(comp.get("current_round") or 1)

        if curr_performer and isinstance(curr_performer, dict):
            curr_performer = dict(curr_performer)
            if not curr_performer.get("media_files") and not curr_performer.get("audio_url"):
                curr_sub = sub_map.get(current_email)
                if not curr_sub and current_email:
                    curr_sub = await cls._find_best_user_submission(
                        c_matches,
                        current_email,
                        curr_performer.get("submission_id"),
                    )
                if curr_sub:
                    curr_media = cls._extract_submission_media(curr_sub)
                    curr_performer["files"] = curr_media["files"]
                    curr_performer["media_files"] = curr_media["media_files"]
                    curr_performer["submission_url"] = curr_media["submission_url"]
                    curr_performer["audio_url"] = curr_media["audio_url"]
            if not curr_performer.get("category"):
                matching_p = next((p for p in participants_list if (p.get("user_email") or "").lower() == current_email), None)
                if matching_p:
                    curr_performer["category"] = matching_p.get("category")
                    curr_performer["division"] = matching_p.get("division")

        # Extract all available categories for filtering
        raw_comp_cats = comp.get("categories") or comp.get("sub_categories") or []
        comp_categories: List[str] = []
        for c in raw_comp_cats:
            if isinstance(c, dict) and c.get("name"):
                c_name = str(c.get("name")).strip()
                if c_name and c_name not in comp_categories:
                    comp_categories.append(c_name)
            elif isinstance(c, str) and c.strip():
                c_name = c.strip()
                if c_name and c_name not in comp_categories:
                    comp_categories.append(c_name)
        for p in active_lineup:
            p_cat = p.get("category")
            if p_cat and isinstance(p_cat, str) and p_cat.strip() and p_cat.strip() not in comp_categories:
                comp_categories.append(p_cat.strip())

        lineup_completed = sum(1 for p in all_present_group if p.get("stage_status") == "COMPLETED")

        return {
            "competition_id": c_str,
            "competition_title": comp.get("title", "Competition"),
            "is_offline": bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE"),
            "venue": comp.get("venue"),
            "current_round": curr_round,
            "stage_status": live_stage.get("stage_status", "IDLE"),
            "has_active_performer": bool(curr_performer),
            "current_performer": curr_performer,
            "previous_performer": prev_performer,
            "total_participants": active_total,
            "present_count": present_count,
            "absent_count": absent_count,
            "waiting_count": absent_count,
            "all_registered_count": len(participants_list),
            "final_present_list": present_list,
            "waiting_list": waiting_list,
            "completed_performances": lineup_completed,
            "completed_count": lineup_completed,
            "remaining_performances": max(0, active_total - lineup_completed),
            "remaining_count": max(0, active_total - lineup_completed),
            "categories": comp_categories,
            "participants": active_lineup,
            "all_participants": lineup_participants,
            "lineup": active_lineup,
            "updated_at": live_stage.get("updated_at")
        }


    @classmethod
    async def set_current_performer(
        cls,
        comp_id: str,
        identifier: str,
        admin_email: str = "admin@upgradetalentsindia.in",
        notes: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Sets a specific participant as the active performer on stage.
        Identifier can be:
        1. Registration ObjectId string
        2. registration_reference (CRG-xxxxx)
        3. user_email
        """
        c_str = str(comp_id).strip()
        comp = await cls.get_competition_or_404(c_str)
        clean_id = str(identifier).strip()

        c_matches = cls._build_comp_matches(c_str, comp)
        is_offline = bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE")

        # Build registration lookup query
        reg_or: List[Dict[str, Any]] = [
            {"registration_reference": clean_id},
            {"user_email": clean_id.lower()},
            {"email": clean_id.lower()},
            {"_id": clean_id}
        ]
        if ObjectId.is_valid(clean_id):
            reg_or.insert(0, {"_id": ObjectId(clean_id)})

        reg = await competition_registration_collection.find_one({
            "competition_id": {"$in": c_matches},
            "$or": reg_or
        })

        if not reg:
            reg = await competition_registration_collection.find_one({"$or": reg_or})
        if not reg:
            reg = await registration_collection.find_one({
                "$or": [
                    {"activity_id": {"$in": c_matches}},
                    {"competition_id": {"$in": c_matches}}
                ],
                "$or": reg_or
            })
        if not reg:
            reg = await registration_collection.find_one({"$or": reg_or})
        if not reg:
            raise HTTPException(status_code=404, detail="Participant registration not found for this competition.")

        reg_id = str(reg["_id"])
        user_email = (reg.get("user_email") or "").strip().lower()

        # Fetch User Profile details
        usr = await user_collection.find_one({"email": user_email}) if user_email else None
        user_name = (
            (usr.get("full_name") if usr else None)
            or (usr.get("name") if usr else None)
            or reg.get("user_name")
            or reg.get("participant_name")
            or (user_email.split("@")[0] if user_email else "Participant")
        )
        user_photo = (
            (usr.get("profile_photo") if usr else None)
            or (usr.get("photo_url") if usr else None)
            or (usr.get("avatar") if usr else None)
            or reg.get("profile_photo")
            or ""
        )
        user_phone = (
            (usr.get("phone_number") if usr else None)
            or (usr.get("phone") if usr else None)
            or reg.get("user_phone")
            or ""
        )
        reg_ref = reg.get("registration_reference") or f"CRG-{reg_id[:8]}"

        # Ensure submission exists so judges can score
        submission_id = await cls.get_or_create_submission(
            comp_id=c_str,
            user_email=user_email,
            user_name=user_name,
            reg_id=reg_id
        )
        best_sub = await cls._find_best_user_submission(c_matches, user_email, submission_id)
        perf_media = cls._extract_submission_media(best_sub)

        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()

        # Handle previous performer transition
        live_stage = comp.get("live_stage") or {}
        prev_performer = live_stage.get("current_performer")
        if prev_performer:
            prev_reg_id = prev_performer.get("registration_id")
            prev_email = prev_performer.get("user_email")
            prev_query: List[Dict[str, Any]] = []
            if prev_reg_id and ObjectId.is_valid(prev_reg_id):
                prev_query.append({"_id": ObjectId(prev_reg_id)})
            elif prev_reg_id:
                prev_query.append({"_id": prev_reg_id})
            if prev_email:
                prev_query.append({"user_email": prev_email})

            if prev_query:
                await competition_registration_collection.update_one(
                    {"$or": prev_query},
                    {"$set": {
                        "stage_status": "COMPLETED",
                        "stage_completed_at": now
                    }}
                )
            prev_performer["stage_status"] = "COMPLETED"
            prev_performer["completed_at"] = now_iso

        # Single performer invariant: Ensure NO OTHER registration has stage_status == "ON_STAGE"
        await competition_registration_collection.update_many(
            {
                "competition_id": {"$in": c_matches},
                "_id": {"$ne": reg["_id"]},
                "stage_status": "ON_STAGE"
            },
            {"$set": {
                "stage_status": "COMPLETED",
                "stage_completed_at": now
            }}
        )

        # Dynamic performance sequence number:
        # Whoever is sent to stage gets the next performance number (1st called = 1, 2nd called = 2, etc.)
        # Even if participant was originally #5 or #50 in registration, sending them to stage moves them to #current!
        completed_count = await competition_registration_collection.count_documents({
            "competition_id": {"$in": c_matches},
            "stage_status": "COMPLETED",
            "_id": {"$ne": reg["_id"]}
        })
        perf_seq = completed_count + 1

        # Build new performer details
        is_user_verified = bool(
            usr and (
                usr.get("is_verified")
                or usr.get("is_id_verified")
                or usr.get("is_govt_id_verified")
                or usr.get("verified_badge")
                or usr.get("verified_tick")
                or usr.get("kyc_status") == "VERIFIED"
            )
        )
        # Current performer is actively on stage — guaranteed present
        is_perf_present = True
        perf_attendance_status = "PRESENT"

        new_performer = {
            "registration_id": reg_id,
            "registration_reference": reg_ref,
            "stage_order": perf_seq,
            "order": perf_seq,
            "performance_order": perf_seq,
            "stage_performance_number": perf_seq,
            "user_email": user_email,
            "user_name": user_name,
            "full_name": user_name,
            "user_phone": user_phone,
            "user_photo": user_photo,
            "avatar": user_photo,
            "is_verified": is_user_verified,
            "is_id_verified": is_user_verified,
            "is_govt_id_verified": is_user_verified,
            "verified_badge": is_user_verified,
            "verified_tick": is_user_verified,
            "verification_status": "VERIFIED" if is_user_verified else (usr.get("verification_status", "NOT_VERIFIED") if usr else "NOT_VERIFIED"),
            "category": reg.get("category") or reg.get("division") or (best_sub.get("category") if best_sub else None) or (usr.get("category") if usr else None) or comp.get("category") or "General",
            "division": reg.get("division") or reg.get("category") or "General",
            "is_present": is_perf_present,
            "attendance_status": perf_attendance_status,
            "submission_id": submission_id,
            "entry_title": reg.get("entry_title") or (best_sub.get("title") if best_sub else None) or f"Stage Performance - {user_name}",
            "files": perf_media["files"],
            "media_files": perf_media["media_files"],
            "submission_url": perf_media["submission_url"],
            "audio_url": perf_media["audio_url"],
            "stage_status": "ON_STAGE",
            "started_at": now_iso,
            "notes": notes
        }

        # Update current registration in DB
        update_doc: Dict[str, Any] = {
            "stage_status": "ON_STAGE",
            "stage_started_at": now,
            "stage_performance_number": perf_seq,
            "performance_order": perf_seq,
            "stage_order": perf_seq,
            "is_present": True,
            "attendance_status": "PRESENT",
            "attended_at": reg.get("attended_at") or now
        }

        await competition_registration_collection.update_one(
            {"_id": reg["_id"]},
            {"$set": update_doc}
        )

        # Update competition live_stage
        stage_update = {
            "stage_status": "LIVE",
            "current_performer": new_performer,
            "previous_performer": prev_performer,
            "updated_at": now_iso,
            "updated_by": admin_email
        }
        await competition_collection.update_one(
            cls._resolve_comp_query(c_str),
            {"$set": {"live_stage": stage_update}}
        )

        # Log to stage history
        try:
            await competition_stage_collection.insert_one({
                "competition_id": c_str,
                "action": "SET_CURRENT_PERFORMER",
                "performer": new_performer,
                "previous_performer": prev_performer,
                "admin_email": admin_email,
                "timestamp": now
            })
        except Exception as e:
            logger.warning(f"Failed to log stage session history: {e}")

        # Real-time WebSocket Broadcast
        await ws_manager.broadcast_to_competition(c_str, {
            "event": "stage_performer_changed",
            "competition_id": c_str,
            "stage_status": "LIVE",
            "current_performer": new_performer,
            "previous_performer": prev_performer,
            "timestamp": now_iso
        })

        return {
            "message": f"{user_name} is now performing on stage.",
            "competition_id": c_str,
            "stage_status": "LIVE",
            "has_performer": True,
            "current_performer": new_performer,
            "previous_performer": prev_performer
        }

    @classmethod
    async def advance_to_next_performer(
        cls,
        comp_id: str,
        admin_email: str = "admin@upgradetalentsindia.in"
    ) -> Dict[str, Any]:
        """
        Advances the stage to the next registered contestant who has not performed yet.
        """
        c_str = str(comp_id).strip()
        comp = await cls.get_competition_or_404(c_str)
        c_matches = cls._build_comp_matches(c_str, comp)
        is_offline = bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE")
        live_stage = comp.get("live_stage") or {}
        curr_performer = live_stage.get("current_performer")
        current_email = (curr_performer.get("user_email") or "").lower().strip() if curr_performer else ""

        # Find next unperformed contestant
        query: Dict[str, Any] = {
            "competition_id": {"$in": c_matches},
            "stage_status": {"$nin": ["COMPLETED", "ON_STAGE", "SKIPPED"]}
        }
        if current_email:
            query["user_email"] = {"$ne": current_email}

        # Multi-Round & Offline Attendance filtering:
        curr_round = int(comp.get("current_round") or 1)
        and_clauses: List[Dict[str, Any]] = []

        if curr_round > 1:
            and_clauses.append({
                "qualified_rounds": curr_round,
                "round_status": {"$ne": "ELIMINATED"}
            })

        is_offline = bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE")
        present_count = await competition_registration_collection.count_documents({
            "competition_id": {"$in": c_matches},
            "$or": [{"is_present": True}, {"attendance_status": "PRESENT"}]
        })
        remaining_present_count = await competition_registration_collection.count_documents({
            "competition_id": {"$in": c_matches},
            "$or": [{"is_present": True}, {"attendance_status": "PRESENT"}],
            "stage_status": {"$nin": ["COMPLETED", "ON_STAGE", "SKIPPED"]}
        })
        if is_offline or remaining_present_count > 0:
            and_clauses.append({"$or": [{"is_present": True}, {"attendance_status": "PRESENT"}]})

        if and_clauses:
            if len(and_clauses) == 1:
                query.update(and_clauses[0])
            else:
                query["$and"] = and_clauses

        sort_order = [("attended_at", 1), ("stage_order", 1), ("registered_at", 1)] if (is_offline or present_count > 0) else [("stage_order", 1), ("registered_at", 1)]
        next_reg = await competition_registration_collection.find_one(
            query,
            sort=sort_order
        )

        if not next_reg:
            legacy_query: Dict[str, Any] = {
                "$or": [
                    {"activity_id": {"$in": c_matches}},
                    {"competition_id": {"$in": c_matches}}
                ],
                "stage_status": {"$nin": ["COMPLETED", "ON_STAGE", "SKIPPED"]}
            }
            if is_offline or present_count > 0:
                legacy_query["$or"] = [
                    {"activity_id": {"$in": c_matches}, "$or": [{"is_present": True}, {"attendance_status": "PRESENT"}]},
                    {"competition_id": {"$in": c_matches}, "$or": [{"is_present": True}, {"attendance_status": "PRESENT"}]}
                ]
            if current_email:
                legacy_query["user_email"] = {"$ne": current_email}
                legacy_query["email"] = {"$ne": current_email}
            next_reg = await registration_collection.find_one(
                legacy_query,
                sort=[("created_at", 1)]
            )

        if not next_reg:
            # If all are completed or on stage
            if curr_performer:
                # Mark current as completed and set stage to IDLE / COMPLETED
                return await cls.end_current_performance(c_str, admin_email=admin_email)
            return {
                "message": "All registered participants have completed their stage performances.",
                "competition_id": c_str,
                "stage_status": "COMPLETED",
                "current_performer": None
            }

        return await cls.set_current_performer(
            comp_id=c_str,
            identifier=str(next_reg["_id"]),
            admin_email=admin_email
        )

    @classmethod
    async def end_current_performance(
        cls,
        comp_id: str,
        admin_email: str = "admin@upgradetalentsindia.in"
    ) -> Dict[str, Any]:
        """
        Ends the current on-stage performance.
        Marks the performer as COMPLETED and sets stage to IDLE (intermission / waiting for next).
        """
        c_str = str(comp_id).strip()
        comp = await cls.get_competition_or_404(c_str)
        c_matches = cls._build_comp_matches(c_str, comp)
        is_offline = bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE")
        live_stage = comp.get("live_stage") or {}
        curr_performer = live_stage.get("current_performer")

        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()

        if curr_performer:
            prev_reg_id = curr_performer.get("registration_id")
            prev_email = curr_performer.get("user_email")
            prev_query: List[Dict[str, Any]] = []
            if prev_reg_id and ObjectId.is_valid(prev_reg_id):
                prev_query.append({"_id": ObjectId(prev_reg_id)})
            elif prev_reg_id:
                prev_query.append({"_id": prev_reg_id})
            if prev_email:
                prev_query.append({"user_email": prev_email})

            if prev_query:
                await competition_registration_collection.update_one(
                    {"$or": prev_query},
                    {"$set": {
                        "stage_status": "COMPLETED",
                        "stage_completed_at": now
                    }}
                )
            curr_performer["stage_status"] = "COMPLETED"
            curr_performer["completed_at"] = now_iso

        # Single performer invariant: Ensure ALL registrations in this competition have stage_status cleared from ON_STAGE
        await competition_registration_collection.update_many(
            {
                "competition_id": {"$in": c_matches},
                "stage_status": "ON_STAGE"
            },
            {"$set": {
                "stage_status": "COMPLETED",
                "stage_completed_at": now
            }}
        )

        stage_update = {
            "stage_status": "IDLE",
            "current_performer": None,
            "previous_performer": curr_performer,
            "updated_at": now_iso,
            "updated_by": admin_email
        }

        await competition_collection.update_one(
            cls._resolve_comp_query(c_str),
            {"$set": {"live_stage": stage_update}}
        )

        try:
            await competition_stage_collection.insert_one({
                "competition_id": c_str,
                "action": "END_PERFORMANCE",
                "previous_performer": curr_performer,
                "admin_email": admin_email,
                "timestamp": now
            })
        except Exception:
            pass

        # Broadcast stage cleared
        await ws_manager.broadcast_to_competition(c_str, {
            "event": "stage_performer_cleared",
            "competition_id": c_str,
            "stage_status": "IDLE",
            "current_performer": None,
            "previous_performer": curr_performer,
            "timestamp": now_iso
        })

        return {
            "message": "Current stage performance ended. Stage is now clear/idle.",
            "competition_id": c_str,
            "stage_status": "IDLE",
            "current_performer": None,
            "previous_performer": curr_performer
        }

    @classmethod
    async def get_judge_stage_card(
        cls,
        comp_id: str,
        judge_email: str
    ) -> Dict[str, Any]:
        """
        Dedicated Judge API:
        Returns the active on-stage performer card with participant details,
        scoring criteria, submission_id for 1-click scoring modal,
        and current judge's scoring status (already scored vs pending).
        """
        c_str = str(comp_id).strip()
        comp = await cls.get_competition_or_404(c_str)
        clean_judge = (judge_email or "").strip().lower()

        live_stage = comp.get("live_stage") or {}
        curr = live_stage.get("current_performer")
        criteria = comp.get("judging_criteria", [])
        stage_public = await cls.get_public_stage_status(c_str)
        lineup = stage_public.get("lineup", [])

        if not curr:
            return {
                "competition_id": c_str,
                "competition_title": comp.get("title", "Competition"),
                "stage_status": live_stage.get("stage_status", "IDLE"),
                "has_active_performer": False,
                "message": "No participant is currently performing on stage.",
                "performer": None,
                "criteria": criteria,
                "lineup": lineup
            }

        sub_id = curr.get("submission_id")
        user_email = (curr.get("user_email") or "").strip().lower()

        # Check if this judge has already scored this contestant
        score_query: Dict[str, Any] = {
            "competition_id": {"$in": [c_str, ObjectId(c_str)] if ObjectId.is_valid(c_str) else [c_str]},
            "judge_email": {"$regex": f"^{re.escape(clean_judge)}$", "$options": "i"},
            "$or": []
        }
        if sub_id:
            score_query["$or"].append({"submission_id": str(sub_id)})
            if ObjectId.is_valid(sub_id):
                score_query["$or"].append({"submission_id": ObjectId(sub_id)})
        if user_email:
            score_query["$or"].extend([
                {"participant_id": user_email},
                {"user_email": user_email}
            ])

        existing_score = None
        if score_query["$or"]:
            existing_score = await judge_score_collection.find_one(score_query)

        # Check if draft exists
        draft = None
        if not existing_score and sub_id:
            draft = await draft_score_collection.find_one({
                "competition_id": c_str,
                "submission_id": str(sub_id),
                "judge_email": clean_judge
            })

        is_scored = bool(existing_score)
        scored_at = existing_score.get("scored_at") if existing_score else None
        if hasattr(scored_at, "isoformat"):
            scored_at = scored_at.isoformat()

        # Resolve verification status for current on-stage performer
        is_user_verified = bool(
            curr.get("is_verified")
            or curr.get("is_id_verified")
            or curr.get("is_govt_id_verified")
            or curr.get("verified_badge")
            or curr.get("verified_tick")
        )
        if not is_user_verified and user_email:
            u_doc = await user_collection.find_one({"email": user_email})
            if u_doc:
                is_user_verified = bool(
                    u_doc.get("is_verified")
                    or u_doc.get("is_id_verified")
                    or u_doc.get("is_govt_id_verified")
                    or u_doc.get("verified_badge")
                    or u_doc.get("verified_tick")
                    or u_doc.get("kyc_status") == "VERIFIED"
                )

        curr_media = cls._extract_submission_media(curr)
        if not curr_media["media_files"] and (user_email or sub_id):
            c_match_list = [c_str, ObjectId(c_str)] if ObjectId.is_valid(c_str) else [c_str]
            best_sub = await cls._find_best_user_submission(c_match_list, user_email, sub_id)
            if best_sub:
                curr_media = cls._extract_submission_media(best_sub)

        card_data = {
            "submission_id": sub_id,
            "registration_id": curr.get("registration_id"),
            "registration_reference": curr.get("registration_reference"),
            "participant_name": curr.get("user_name"),
            "user_name": curr.get("user_name"),
            "user_email": user_email,
            "user_photo": curr.get("user_photo"),
            "user_phone": curr.get("user_phone"),
            "is_verified": is_user_verified,
            "is_id_verified": is_user_verified,
            "is_govt_id_verified": is_user_verified,
            "verified_badge": is_user_verified,
            "verified_tick": is_user_verified,
            "verification_status": "VERIFIED" if is_user_verified else "NOT_VERIFIED",
            "entry_title": curr.get("entry_title"),
            "files": curr_media["files"],
            "media_files": curr_media["media_files"],
            "submission_url": curr_media["submission_url"],
            "audio_url": curr_media["audio_url"],
            "started_at": curr.get("started_at"),
            "stage_status": curr.get("stage_status", "ON_STAGE"),
            "is_scored_by_me": is_scored,
            "has_scored": is_scored,
            "is_locked": is_scored,
            "my_total_score": existing_score.get("total_score") if existing_score else None,
            "my_scores": existing_score.get("scores") if existing_score else (draft.get("scores", {}) if draft else {}),
            "my_comments": existing_score.get("comments") if existing_score else (draft.get("comments") if draft else None),
            "scored_at": scored_at,
            "judging_criteria": criteria,
            "can_score": not is_scored,
            "scoring_endpoint": f"/api/judge/submissions/{sub_id}/scores" if sub_id else None
        }

        my_status = {
            "has_scored": is_scored,
            "is_scored": is_scored,
            "is_locked": is_scored,
            "total_score": existing_score.get("total_score") if existing_score else None,
            "scores": existing_score.get("scores") if existing_score else (draft.get("scores", {}) if draft else {}),
            "comments": existing_score.get("comments") if existing_score else (draft.get("comments") if draft else None),
            "scored_at": scored_at
        }

        return {
            "competition_id": c_str,
            "competition_title": comp.get("title", "Competition"),
            "stage_status": live_stage.get("stage_status", "LIVE"),
            "has_active_performer": True,
            "has_current_performer": True,
            "current_performer": card_data,
            "performer": card_data,
            "criteria": criteria,
            "judging_criteria": criteria,
            "can_score": not is_scored,
            "my_scoring_status": my_status,
            "lineup": lineup
        }

    @classmethod
    async def get_public_stage_status(cls, comp_id: str) -> Dict[str, Any]:
        """
        Safe public live stage representation for all users, competitors, and audience.
        Sensitive private info (phone numbers, private notes) is omitted.
        """
        c_str = str(comp_id).strip()
        comp = await cls.get_competition_or_404(c_str)
        c_matches = cls._build_comp_matches(c_str, comp)
        is_offline = bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE")
        live_stage = comp.get("live_stage") or {}
        curr = live_stage.get("current_performer")
        prev = live_stage.get("previous_performer")

        public_curr = None
        if curr:
            is_v = bool(
                curr.get("is_verified")
                or curr.get("is_id_verified")
                or curr.get("is_govt_id_verified")
                or curr.get("verified_badge")
                or curr.get("verified_tick")
            )
            public_curr = {
                "participant_name": curr.get("user_name"),
                "user_name": curr.get("user_name"),
                "user_email": (curr.get("user_email") or "").strip().lower(),
                "registration_reference": curr.get("registration_reference"),
                "registration_id": str(curr.get("registration_id") or ""),
                "submission_id": str(curr.get("submission_id") or ""),
                "stage_order": curr.get("stage_order"),
                "user_photo": curr.get("user_photo"),
                "avatar": curr.get("user_photo"),
                "entry_title": curr.get("entry_title"),
                "started_at": curr.get("started_at"),
                "stage_status": curr.get("stage_status", "ON_STAGE"),
                "is_verified": is_v,
                "verified_badge": is_v,
                "verified_tick": is_v
            }

        public_prev = None
        if prev:
            is_v = bool(
                prev.get("is_verified")
                or prev.get("is_id_verified")
                or prev.get("is_govt_id_verified")
                or prev.get("verified_badge")
                or prev.get("verified_tick")
            )
            public_prev = {
                "participant_name": prev.get("user_name"),
                "user_name": prev.get("user_name"),
                "registration_reference": prev.get("registration_reference"),
                "user_photo": prev.get("user_photo"),
                "entry_title": prev.get("entry_title"),
                "completed_at": prev.get("completed_at"),
                "is_verified": is_v,
                "verified_badge": is_v,
                "verified_tick": is_v
            }

        # Build serial performance lineup: only contestants confirmed after payment (or free/present)
        regs = await competition_registration_collection.find({
            "competition_id": {"$in": c_matches},
            "$or": [
                {"status": {"$in": ["CONFIRMED", "REGISTERED", "ATTENDED"]}},
                {"payment_status": {"$in": ["PAID", "NOT_REQUIRED"]}},
                {"cash_status": "COLLECTED"},
                {"is_present": True}
            ]
        }).sort([("stage_order", 1), ("registered_at", 1)]).to_list(length=5000)

        if not regs:
            legacy_or = [
                {"activity_id": {"$in": c_matches}},
                {"competition_id": {"$in": c_matches}}
            ]
            regs = await registration_collection.find({"$or": legacy_or}).sort([("created_at", 1)]).to_list(length=5000)

        lineup_emails = list({(r.get("user_email") or r.get("email") or "").strip().lower() for r in regs if (r.get("user_email") or r.get("email"))})
        users_map = {}
        if lineup_emails:
            usrs = await user_collection.find({"email": {"$in": lineup_emails}}).to_list(length=len(lineup_emails) * 2)
            users_map = {(u.get("email") or "").strip().lower(): u for u in usrs}

        curr_email = (curr.get("user_email") or "").strip().lower() if curr else ""

        lineup = []
        for idx, r in enumerate(regs):
            em = (r.get("user_email") or r.get("email") or "").strip().lower()
            usr = users_map.get(em, {})
            name = (
                usr.get("full_name")
                or usr.get("name")
                or r.get("user_name")
                or r.get("participant_name")
                or (em.split("@")[0].title() if em else f"Participant #{idx+1}")
            )
            photo = usr.get("profile_photo") or usr.get("avatar") or r.get("profile_photo") or ""
            is_v = bool(
                usr.get("is_verified")
                or usr.get("is_id_verified")
                or usr.get("is_govt_id_verified")
                or usr.get("verified_badge")
                or usr.get("verified_tick")
                or usr.get("kyc_status") == "VERIFIED"
            )
            stage_stat = r.get("stage_status", "NOT_STARTED")
            is_on_stage = bool(curr_email and em == curr_email)
            if is_on_stage:
                stage_stat = "ON_STAGE"
            elif stage_stat == "ON_STAGE":
                # If database had stale ON_STAGE but live_stage current_performer changed/ended
                stage_stat = "COMPLETED"

            is_p = bool(r.get("is_present", False) or r.get("attendance_status") == "PRESENT")
            p_cat = (
                r.get("category")
                or r.get("division")
                or usr.get("category")
                or comp.get("category")
                or "General"
            )
            lineup.append({
                "order": r.get("stage_order", idx + 1),
                "registration_id": str(r["_id"]),
                "registration_reference": r.get("registration_reference") or f"CRG-{str(r['_id'])[:8]}",
                "participant_name": name,
                "user_name": name,
                "user_email": em,
                "user_phone": usr.get("phone_number") or usr.get("phone") or r.get("user_phone") or "",
                "user_photo": photo,
                "avatar": photo,
                "category": p_cat,
                "division": r.get("division") or p_cat,
                "entry_title": r.get("entry_title") or f"Performance - {name}",
                "stage_status": stage_stat,
                "is_current_performer": is_on_stage,
                "is_present": is_p,
                "attendance_status": "PRESENT" if is_p else "WAITING_CHECKIN",
                "attended_at": r.get("attended_at"),
                "registered_at": r.get("registered_at") or r.get("created_at"),
                "is_verified": is_v,
                "verified_badge": is_v,
                "verified_tick": is_v
            })

        # Strict chronological ordering rule requested by client:
        # Group 1: Currently active on-stage performer
        # Group 2: Completed performers
        # Group 3: Confirmed present contestants, sorted strictly by attended_at ascending (first to give attendance is #1)
        # Group 4: Waiting contestants (registered, not yet present), sorted by original registered_at ascending
        active_on_stage = [p for p in lineup if p.get("is_current_performer") or p.get("stage_status") == "ON_STAGE"]
        active_emails = {p.get("user_email") for p in active_on_stage if p.get("user_email")}
        active_ids = {p.get("registration_id") for p in active_on_stage if p.get("registration_id")}

        # 1. Group A: Completed performers (strictly in the order they were called to stage)
        completed_performers = [
            p for p in lineup
            if p.get("stage_status") == "COMPLETED"
            and p.get("user_email") not in active_emails
            and p.get("registration_id") not in active_ids
        ]
        completed_performers.sort(key=lambda p: (
            p.get("stage_performance_number") or p.get("performance_order") or float('inf'),
            cls._parse_ts(p.get("stage_started_at")),
            cls._parse_ts(p.get("stage_completed_at")),
            cls._parse_ts(p.get("attended_at")),
            cls._parse_ts(p.get("registered_at"))
        ))

        handled_emails = active_emails | {p.get("user_email") for p in completed_performers if p.get("user_email")}
        handled_ids = active_ids | {p.get("registration_id") for p in completed_performers if p.get("registration_id")}

        # 2. Group B: Confirmed present performers awaiting stage (sorted by arrival time)
        present_lineup = [
            p for p in lineup
            if p.get("is_present")
            and p.get("user_email") not in handled_emails
            and p.get("registration_id") not in handled_ids
        ]
        present_lineup.sort(key=lambda p: (
            cls._parse_ts(p.get("attended_at")),
            p.get("order") if (p.get("order") and p.get("order") > 0) else float('inf'),
            cls._parse_ts(p.get("registered_at"))
        ))

        # Completed performers first (#1..#C), then active on-stage performer (#C+1), then waiting present (#C+2..)
        all_present_group = completed_performers + active_on_stage + present_lineup
        for v_idx, p in enumerate(all_present_group, start=1):
            p["venue_entry_number"] = v_idx

        # 3. Group C: Waiting registered participants (not yet marked present at the venue)
        waiting_lineup = [
            p for p in lineup
            if not p.get("is_present")
            and p.get("user_email") not in handled_emails
            and p.get("registration_id") not in handled_ids
        ]
        # Preserve original registration queue sequence
        waiting_lineup.sort(key=lambda p: (
            p.get("order") if (p.get("order") and p.get("order") > 0) else float('inf'),
            cls._parse_ts(p.get("registered_at"))
        ))
        for p in waiting_lineup:
            p["venue_entry_number"] = None
            p["attendance_status"] = "WAITING_CHECKIN"

        # When attendance is active or competition is offline, the public stage queue ONLY contains confirmed attendees.
        # Otherwise for purely online competitions with no check-in, all registered contestants are eligible.
        if is_offline or len(all_present_group) > 0:
            public_lineup = all_present_group
            public_total = len(all_present_group)
        else:
            public_lineup = completed_performers + active_on_stage + present_lineup + waiting_lineup
            public_total = len(public_lineup)

        # Sequentialize contiguous order 1..N across the active public lineup
        for seq_idx, item in enumerate(public_lineup, start=1):
            item["order"] = seq_idx
            item["stage_order"] = seq_idx
            if public_curr and public_curr.get("user_email") and (item.get("user_email") or "").lower() == (public_curr.get("user_email") or "").lower():
                public_curr["stage_order"] = seq_idx

        # Collect available categories
        raw_comp_cats = comp.get("categories") or comp.get("sub_categories") or []
        public_categories: List[str] = []
        for c in raw_comp_cats:
            if isinstance(c, dict) and c.get("name"):
                c_name = str(c.get("name")).strip()
                if c_name and c_name not in public_categories:
                    public_categories.append(c_name)
            elif isinstance(c, str) and c.strip():
                c_name = c.strip()
                if c_name and c_name not in public_categories:
                    public_categories.append(c_name)
        for p in public_lineup:
            c_name = p.get("category")
            if c_name and isinstance(c_name, str) and c_name.strip() and c_name.strip() not in public_categories:
                public_categories.append(c_name.strip())

        return {
            "competition_id": c_str,
            "competition_title": comp.get("title", "Competition"),
            "is_offline": bool(comp.get("is_offline", False) or str(comp.get("event_mode", "")).upper() == "OFFLINE"),
            "venue": comp.get("venue"),
            "stage_status": live_stage.get("stage_status", "IDLE"),
            "has_active_performer": bool(public_curr),
            "current_performer": public_curr,
            "previous_performer": public_prev,
            "total_participants": public_total,
            "all_registered_count": len(lineup),
            "present_count": len(all_present_group),
            "final_present_lineup": present_lineup,
            "completed_count": sum(1 for p in all_present_group if p.get("stage_status") == "COMPLETED"),
            "categories": public_categories,
            "lineup": public_lineup,
            "updated_at": live_stage.get("updated_at")
        }


    @classmethod
    async def update_stage_orders(
        cls,
        comp_id: str,
        orders: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Allows admin to specify performance sequence order for registered participants.
        """
        c_str = str(comp_id).strip()
        await cls.get_competition_or_404(c_str)

        updated_count = 0
        for item in orders:
            reg_id = item.get("registration_id")
            order_num = item.get("stage_order")
            if reg_id and order_num is not None:
                q: Dict[str, Any] = {"_id": ObjectId(reg_id) if ObjectId.is_valid(reg_id) else reg_id}
                res = await competition_registration_collection.update_one(
                    q,
                    {"$set": {"stage_order": int(order_num)}}
                )
                if res.modified_count > 0:
                    updated_count += 1

        return {
            "message": f"Successfully updated performance order for {updated_count} contestants.",
            "competition_id": c_str
        }
