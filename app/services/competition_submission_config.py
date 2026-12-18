from typing import Dict, Any, List, Optional
from fastapi import HTTPException
from app.schemas.competition import FieldType


def normalize_submission_settings(data: Dict[str, Any], is_update: bool = False) -> Dict[str, Any]:
    """
    Normalizes and synchronizes competition submission configuration fields:
      - allow_file_upload (bool): Allow documents, images, videos, zip files
      - allow_video_link (bool): Allow YouTube video links
      - allow_video_upload (bool): Allow direct video file uploads (.mp4, .mov, .avi, .mkv)
      - allow_audio_upload (bool): Allow audio uploads (.mp3, .wav, .m4a, etc.)
      - submission_formats (List[str]): List of enabled format names (e.g. ['FILE', 'VIDEO_LINK', 'VIDEO_UPLOAD', 'AUDIO'])
      - submission_format_config (dict): Full configuration metadata
      - dynamic_submission_fields (List[dict]): Schema of fields exposed to participants

    Whichever fields the admin enables during creation or update, only those specific
    fields are exposed and accepted for submissions.
    """
    # Check if any submission format toggle was provided in data
    raw_file = data.get("allow_file_upload")
    raw_image = data.get("allow_image_upload")
    raw_video = data.get("allow_video_link")
    raw_video_upload = data.get("allow_video_upload")
    if raw_video_upload is None:
        raw_video_upload = data.get("allow_video_file")
    raw_audio = data.get("allow_audio_upload")
    raw_formats = data.get("submission_formats")
    raw_cfg = data.get("submission_format_config")
    if hasattr(raw_cfg, "model_dump"):
        raw_cfg = raw_cfg.model_dump()
    raw_dyn = data.get("dynamic_submission_fields")

    has_explicit_flags = any(v is not None for v in [raw_file, raw_image, raw_video, raw_video_upload, raw_audio])
    has_formats = bool(raw_formats and isinstance(raw_formats, list))
    has_cfg = bool(raw_cfg and isinstance(raw_cfg, dict))
    has_dyn = bool(raw_dyn and isinstance(raw_dyn, list) and len(raw_dyn) > 0)

    # If this is an update and no submission-related fields were provided, leave as-is
    if is_update and not (has_explicit_flags or has_formats or has_cfg or has_dyn):
        return data

    f_enabled = False
    img_only = False
    v_enabled = False
    vu_enabled = False
    a_enabled = False

    if has_explicit_flags:
        if raw_file is not None:
            f_enabled = bool(raw_file)
        if raw_image is True:
            if not raw_file:
                img_only = True
            f_enabled = True
        if raw_video is not None:
            v_enabled = bool(raw_video)
        if raw_video_upload is not None:
            vu_enabled = bool(raw_video_upload)
        if raw_audio is not None:
            a_enabled = bool(raw_audio)

    elif has_formats:
        fmt_upper = [str(x).strip().upper() for x in raw_formats if x]
        if any(x in fmt_upper for x in ["FILE", "FILES", "DOCUMENT", "IMAGE", "ART", "PHOTO", "PICTURE"]):
            f_enabled = True
            if "IMAGE" in fmt_upper and not any(x in fmt_upper for x in ["FILE", "FILES", "DOCUMENT"]):
                img_only = True
        if any(x in fmt_upper for x in ["VIDEO_LINK", "YOUTUBE", "VIDEO_URL"]):
            v_enabled = True
        if any(x in fmt_upper for x in ["VIDEO_UPLOAD", "VIDEO_FILE", "VIDEO", "MP4", "MOV", "AVI", "MKV"]):
            vu_enabled = True
        if any(x in fmt_upper for x in ["AUDIO", "AUDIO_UPLOAD", "MP3", "AUDIO_FILE"]):
            a_enabled = True

    elif has_cfg and isinstance(raw_cfg, dict):
        if raw_cfg.get("allow_file_upload") is not None:
            f_enabled = bool(raw_cfg["allow_file_upload"])
        if raw_cfg.get("allow_video_link") is not None:
            v_enabled = bool(raw_cfg["allow_video_link"])
        if raw_cfg.get("allow_video_upload") is not None:
            vu_enabled = bool(raw_cfg["allow_video_upload"])
        if raw_cfg.get("allow_audio_upload") is not None:
            a_enabled = bool(raw_cfg["allow_audio_upload"])
        if raw_cfg.get("allowed_submission_types"):
            t_upper = [str(x).strip().upper() for x in raw_cfg["allowed_submission_types"] if x]
            if any(x in t_upper for x in ["FILE", "DOCUMENT", "IMAGE"]):
                f_enabled = True
            if any(x in t_upper for x in ["VIDEO_LINK", "YOUTUBE"]):
                v_enabled = True
            if any(x in t_upper for x in ["VIDEO", "VIDEO_UPLOAD", "VIDEO_FILE", "MP4"]):
                vu_enabled = True
            if any(x in t_upper for x in ["AUDIO", "MP3"]):
                a_enabled = True

    elif has_dyn:
        # Infer settings from provided dynamic_submission_fields
        for field in raw_dyn:
            f_dict = field.model_dump() if hasattr(field, "model_dump") else (field if isinstance(field, dict) else {})
            f_type = str(f_dict.get("type", "")).upper()
            f_name = str(f_dict.get("name", "")).lower()
            f_label = str(f_dict.get("label", "")).lower()
            f_formats = [str(x).strip().lower() for x in (f_dict.get("allowed_formats") or []) if x]

            if f_type == "VIDEO" or "video" in f_name or "video" in f_label:
                if any(ext in f_formats for ext in ("mp4", "mov", "avi", "mkv", "webm", "m4v")) or "file" in f_name or "upload" in f_name:
                    vu_enabled = True
                if not f_formats or "youtube" in f_formats or "link" in f_name or "url" in f_type.lower():
                    v_enabled = True
            elif f_type == "URL" and ("video" in f_name or "video" in f_label):
                v_enabled = True
            if "audio" in f_name or "audio" in f_label or f_type == "AUDIO":
                a_enabled = True
            if f_type in ("DOCUMENT", "IMAGE", "TEXT") or "file" in f_name or "document" in f_name or "upload" in f_name:
                f_enabled = True

    else:
        # Default fallback for new competitions where admin did not specify toggles:
        # By default, keep file upload enabled.
        f_enabled = True
        v_enabled = False
        vu_enabled = False
        a_enabled = False

    # Validation: at least one submission format must be enabled
    if not (f_enabled or v_enabled or vu_enabled or a_enabled):
        raise HTTPException(
            status_code=400,
            detail="At least one submission format (File upload, Video link, Video upload, or Audio upload) must be enabled for this competition."
        )

    # Generate or sync dynamic_submission_fields
    final_fields: List[Dict[str, Any]] = []

    dyn_matches = False
    if has_dyn:
        has_doc = any(
            (f.get("type") in ("DOCUMENT", "IMAGE", "TEXT") or "file" in str(f.get("name", "")).lower())
            for f in raw_dyn if isinstance(f, dict)
        )
        has_vid = any(
            (f.get("type") in ("VIDEO", "URL") or "video" in str(f.get("name", "")).lower())
            for f in raw_dyn if isinstance(f, dict)
        )
        has_aud = any(
            (f.get("type") == "AUDIO" or "audio" in str(f.get("name", "")).lower())
            for f in raw_dyn if isinstance(f, dict)
        )
        any_vid_enabled = v_enabled or vu_enabled
        # Check if raw_dyn contradicts the enabled toggles
        if (has_doc and not f_enabled) or (has_vid and not any_vid_enabled) or (has_aud and not a_enabled) or (f_enabled and not has_doc) or (any_vid_enabled and not has_vid) or (a_enabled and not has_aud):
            dyn_matches = False
        else:
            dyn_matches = True

    if has_dyn and dyn_matches:
        # Admin provided custom dynamic fields that align with the enabled toggles
        for f in raw_dyn:
            f_dict = f.model_dump() if hasattr(f, "model_dump") else (dict(f) if isinstance(f, dict) else {})
            final_fields.append(f_dict)
    else:
        # Synthesize standard dynamic fields according to whichever toggles admin enabled
        order = 1
        if f_enabled:
            if img_only:
                final_fields.append({
                    "name": "artwork_image",
                    "label": "Artwork / Image Upload",
                    "type": FieldType.IMAGE.value,
                    "description": "Upload image / artwork entry (.png, .jpg, .jpeg, .webp, .gif, .heic, .heif, .avif, .tiff, .bmp)",
                    "required": True,
                    "allowed_formats": ["png", "jpg", "jpeg", "webp", "gif", "heic", "heif", "avif", "tiff", "bmp"],
                    "max_size_mb": 25.0,
                    "display_order": order
                })
            else:
                final_fields.append({
                    "name": "file_submission",
                    "label": "File Upload",
                    "type": FieldType.DOCUMENT.value,
                    "description": "Upload document, image, or video entry (.pdf, .png, .jpg, .webp, .heic, .mp4, .mov, .avi, .mkv, .docx, .zip)",
                    "required": True,
                    "allowed_formats": ["pdf", "docx", "doc", "png", "jpg", "jpeg", "webp", "gif", "heic", "heif", "avif", "tiff", "bmp", "zip", "mp4", "mov", "avi", "mkv", "webm", "m4v", "wmv", "flv", "rmvb", "asf", "divx", "f4v", "mxf"],
                    "max_size_mb": 95.0,
                    "display_order": order
                })
            order += 1

        if v_enabled:
            final_fields.append({
                "name": "video_link",
                "label": "Video Upload / YouTube Link",
                "type": FieldType.VIDEO.value,
                "description": "Provide a YouTube link or upload a video file (.mp4, .mov, .avi, .mkv, .webm, .wmv, .flv, etc. up to 95 MB)",
                "required": not vu_enabled,
                "allowed_formats": ["youtube", "mp4", "mov", "avi", "mkv", "webm", "m4v", "wmv", "flv", "rmvb", "asf", "divx", "f4v", "mxf"],
                "max_size_mb": 95.0,
                "display_order": order
            })
            order += 1

        if vu_enabled:
            final_fields.append({
                "name": "video_file",
                "label": "Video File Upload",
                "type": FieldType.VIDEO.value,
                "description": "Upload a video file (.mp4, .mov, .avi, .mkv, .webm, .m4v, .wmv, .flv, etc. up to 95 MB)",
                "required": not v_enabled,
                "allowed_formats": ["mp4", "mov", "avi", "mkv", "webm", "m4v", "wmv", "flv", "mpeg", "3gp", "rmvb", "asf", "divx", "f4v", "mxf"],
                "max_size_mb": 95.0,
                "display_order": order
            })
            order += 1

        if a_enabled:
            final_fields.append({
                "name": "audio_file",
                "label": "Audio / Music Upload",
                "type": FieldType.AUDIO.value,
                "description": "Upload any music or audio file (MP3, WAV, M4A, AAC, OGG, OPUS, WhatsApp Audio, etc.)",
                "required": True,
                "allowed_formats": ["mp3", "wav", "m4a", "aac", "ogg", "opus", "flac", "amr", "wma", "aiff"],
                "max_size_mb": 20.0,
                "display_order": order
            })
            order += 1

    # Build human-readable descriptions and list of allowed submission types
    allowed_types = []
    desc_parts = []
    if f_enabled:
        allowed_types.append("IMAGE" if img_only else "FILE")
        desc_parts.append("Image / Artwork Upload (PNG/JPG/WEBP)" if img_only else "File Upload (PDF/Images/Docs)")
    if v_enabled:
        allowed_types.append("VIDEO_LINK")
        desc_parts.append("YouTube Video Link / Video File")
    if vu_enabled:
        allowed_types.append("VIDEO_UPLOAD")
        desc_parts.append("Direct Video Upload (.mp4, .mov, .avi, .mkv)")
    if a_enabled:
        allowed_types.append("AUDIO")
        desc_parts.append("MP3 Audio File Upload")

    submission_format_config = {
        "allow_file_upload": f_enabled,
        "allow_image_upload": bool(img_only or raw_image or any(
            isinstance(f, dict) and str(f.get("type", "")).upper() == "IMAGE"
            for f in final_fields
        )),
        "allow_video_link": v_enabled,
        "allow_video_upload": vu_enabled,
        "allow_audio_upload": a_enabled,
        "allowed_submission_types": allowed_types,
        "enabled_fields": [f.get("name") for f in final_fields if isinstance(f, dict)],
        "require_all_fields": False if ((v_enabled or vu_enabled) and (a_enabled or (v_enabled and vu_enabled)) and not f_enabled) else (len(allowed_types) <= 1),
        "description": f"Allowed submission types: {', '.join(desc_parts)}" if desc_parts else "No submission format configured."
    }

    # Assign normalized values back to data
    data["allow_file_upload"] = f_enabled
    if raw_image is not None or img_only:
        data["allow_image_upload"] = bool(img_only or raw_image)
    data["allow_video_link"] = v_enabled
    data["allow_video_upload"] = vu_enabled
    data["allow_audio_upload"] = a_enabled
    data["submission_formats"] = allowed_types
    data["submission_format_config"] = submission_format_config
    data["dynamic_submission_fields"] = final_fields

    return data


def sanitize_competition_categories(comp: Dict[str, Any]) -> Dict[str, Any]:
    """
    Sanitizes competition categories:
    - Normalizes open-age categories (when min and max age are blank/omitted) to 'Open for all ages'.
    - Eliminates legacy artifacts where categories (e.g. 'Group') were defaulted to '8-14'
      by old admin defaults.
    - Accurately builds age_limit labels from min_age and max_age.
    """
    if not comp or not isinstance(comp, dict):
        return comp

    cats = comp.get("categories")
    if not isinstance(cats, list) or not cats:
        return comp

    sanitized = []
    for cat in cats:
        if not isinstance(cat, dict):
            sanitized.append(cat)
            continue
        c = dict(cat)
        c_name = str(c.get("name") or "").strip()
        min_a = c.get("min_age")
        max_a = c.get("max_age")
        age_lim = c.get("age_limit")
        desc = c.get("description")

        if min_a == "" or min_a is False:
            min_a = None
        if max_a == "" or max_a is False:
            max_a = None
        if min_a is not None:
            try:
                min_a = int(min_a)
            except (ValueError, TypeError):
                min_a = None
        if max_a is not None:
            try:
                max_a = int(max_a)
            except (ValueError, TypeError):
                max_a = None

        is_open = False
        if isinstance(age_lim, str):
            al_lower = age_lim.strip().lower()
            if any(w in al_lower for w in ["open", "all ages", "any", "no limit"]):
                is_open = True

        # Detect legacy artifact where Group was defaulted to 8-14
        if c_name.lower() == "group" and min_a == 8 and max_a == 14:
            if not desc or not any(w in str(desc).lower() for w in ["year", "yr", "age"]):
                is_open = True

        if is_open:
            c["min_age"] = None
            c["max_age"] = None
            c["age_limit"] = "Open for all ages"
        elif min_a is None and max_a is None and not age_lim:
            c["min_age"] = None
            c["max_age"] = None
            c["age_limit"] = "Open for all ages"
        else:
            c["min_age"] = min_a
            c["max_age"] = max_a
            if min_a is not None and max_a is not None:
                c["age_limit"] = f"{min_a}-{max_a} years"
            elif min_a is not None:
                c["age_limit"] = f"{min_a}+ years"
            elif max_a is not None:
                c["age_limit"] = f"Up to {max_a} years"
            else:
                c["age_limit"] = "Open for all ages"

        sanitized.append(c)

    comp["categories"] = sanitized
    return comp


def enrich_competition_submission_config(comp: Dict[str, Any]) -> Dict[str, Any]:
    """
    Ensures that any competition document read from MongoDB has the complete,
    consistent submission format configuration, even if it was created before
    explicit submission toggles were added. Also sanitizes category age limits.
    """
    if not comp or not isinstance(comp, dict):
        return comp

    sanitize_competition_categories(comp)

    if "submission_format_config" in comp and comp["submission_format_config"] is not None:
        cfg = comp["submission_format_config"]
        comp["allow_file_upload"] = comp.get("allow_file_upload", cfg.get("allow_file_upload", True))
        comp["allow_image_upload"] = comp.get("allow_image_upload", cfg.get("allow_image_upload", False))
        comp["allow_video_link"] = comp.get("allow_video_link", cfg.get("allow_video_link", False))
        comp["allow_video_upload"] = comp.get("allow_video_upload", cfg.get("allow_video_upload", False))
        comp["allow_audio_upload"] = comp.get("allow_audio_upload", cfg.get("allow_audio_upload", False))
        return comp

    # If missing, normalize non-destructively
    temp = dict(comp)
    try:
        normalized = normalize_submission_settings(temp, is_update=False)
        comp["allow_file_upload"] = normalized.get("allow_file_upload", True)
        comp["allow_image_upload"] = normalized.get("allow_image_upload", comp.get("allow_image_upload", False))
        comp["allow_video_link"] = normalized.get("allow_video_link", False)
        comp["allow_video_upload"] = normalized.get("allow_video_upload", False)
        comp["allow_audio_upload"] = normalized.get("allow_audio_upload", False)
        comp["submission_formats"] = normalized.get("submission_formats", ["FILE"])
        comp["submission_format_config"] = normalized.get("submission_format_config")
        if not comp.get("dynamic_submission_fields"):
            comp["dynamic_submission_fields"] = normalized.get("dynamic_submission_fields", [])
    except Exception:
        # Fallback safe defaults
        comp["allow_file_upload"] = comp.get("allow_file_upload", True)
        comp["allow_image_upload"] = comp.get("allow_image_upload", False)
        comp["allow_video_link"] = comp.get("allow_video_link", False)
        comp["allow_video_upload"] = comp.get("allow_video_upload", False)
        comp["allow_audio_upload"] = comp.get("allow_audio_upload", False)
        comp["submission_formats"] = ["FILE"] if comp["allow_file_upload"] else []
        comp["submission_format_config"] = {
            "allow_file_upload": comp["allow_file_upload"],
            "allow_image_upload": comp["allow_image_upload"],
            "allow_video_link": comp["allow_video_link"],
            "allow_video_upload": comp["allow_video_upload"],
            "allow_audio_upload": comp["allow_audio_upload"],
            "allowed_submission_types": comp["submission_formats"],
            "description": "Default submission format configuration"
        }

    return comp
