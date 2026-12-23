import os
import io
import re
import logging
from typing import Any, Optional, Tuple
from urllib.parse import urlparse
import cloudinary
import cloudinary.uploader
import cloudinary.utils
from app.core.config import settings

logger = logging.getLogger(__name__)

cloudinary.config(
    cloud_name=settings.CLOUDINARY_CLOUD_NAME,
    api_key=settings.CLOUDINARY_API_KEY,
    api_secret=settings.CLOUDINARY_API_SECRET,
    secure=True,
)


def is_valid_cloudinary_url(url: Optional[str]) -> bool:
    """
    Strictly validates that a URL is a genuine Cloudinary secure URL
    belonging to the configured cloud name, and NOT a fake/demo/placeholder URL.
    """
    if not url or not isinstance(url, str):
        return False

    url_clean = url.strip()

    # Must start with standard Cloudinary CDN domain
    if not (
        url_clean.startswith("https://res.cloudinary.com/")
        or url_clean.startswith("http://res.cloudinary.com/")
    ):
        return False

    # Strictly reject fake demo or placeholder URLs
    forbidden_indicators = ["/demo/", "example.com", "placeholder", "fake"]
    if any(fi in url_clean.lower() for fi in forbidden_indicators):
        logger.warning(f"Rejected suspicious/fake Cloudinary URL: {url_clean}")
        return False

    # Must contain configured cloud name if configured
    if settings.CLOUDINARY_CLOUD_NAME:
        expected_cloud = settings.CLOUDINARY_CLOUD_NAME.strip().lower()
        # The cloud name appears right after res.cloudinary.com/
        # e.g., https://res.cloudinary.com/<cloud_name>/image/upload/...
        parts = url_clean.split("res.cloudinary.com/")
        if len(parts) > 1:
            cloud_segment = parts[1].split("/")[0].lower()
            if cloud_segment != expected_cloud:
                logger.warning(
                    f"Cloudinary URL cloud name mismatch: expected '{expected_cloud}', got '{cloud_segment}' in {url_clean}"
                )
                return False

    return True


def upload_image(
    file_data: Any,
    folder: str = "eventora/profiles",
    resource_type: str = "auto",
    filename: Optional[str] = None,
) -> Optional[str]:
    """
    Upload file or media stream to Cloudinary with multi-strategy fallback.
    Supports images, audio, video, and raw documents (PDFs, etc.).
    Preserves original file extensions and handles seekable streams/bytes safely.
    Strictly validates that returned URL is a genuine Cloudinary URL under configured cloud.
    """
    if not settings.CLOUDINARY_CLOUD_NAME or not settings.CLOUDINARY_API_KEY:
        logger.error("Cloudinary credentials not configured in settings.")
        return None

    # Rewind stream if it is a seekable file-like object
    if hasattr(file_data, "seek"):
        try:
            file_data.seek(0)
        except Exception:
            pass

    # Extract clean filename if provided
    clean_filename = None
    ext = ""
    if filename:
        clean_filename = os.path.basename(filename)
        ext = os.path.splitext(clean_filename)[1].lower()

    upload_options: dict[str, Any] = {
        "folder": folder,
        "resource_type": resource_type,
    }

    if clean_filename:
        upload_options["use_filename"] = True
        upload_options["unique_filename"] = True
        upload_options["filename_override"] = clean_filename

    # Normalize phone/camera/RAW/design formats into browser-friendly WEBP/PNG when Cloudinary supports it.
    # Exotic design/RAW formats (.xcf, .kra, .fig, .afphoto, .afdesign, .cr3, etc.) automatically fall back to raw storage.
    webp_norm_exts = {
        ".heic", ".heif", ".tiff", ".tif", ".bmp", ".wbmp", ".jxl",
        ".tga", ".targa", ".exr", ".hdr",
        ".dng", ".cr2", ".cr3", ".nef", ".nrw", ".arw", ".srf", ".sr2",
        ".raf", ".orf", ".rw2", ".pef",
    }
    png_norm_exts = {".psd", ".psb", ".ai", ".eps", ".icns"}
    target_norm_fmt = "webp" if ext in webp_norm_exts else ("png" if ext in png_norm_exts else None)

    if resource_type == "auto" and target_norm_fmt:
        try:
            norm_opts = {**upload_options, "resource_type": "image", "format": target_norm_fmt}
            response = cloudinary.uploader.upload(file_data, **norm_opts)
            secure_url = response.get("secure_url")
            if secure_url and is_valid_cloudinary_url(secure_url):
                logger.info(f"Normalized {ext} art/image to browser-playable {target_norm_fmt.upper()} on Cloudinary: {secure_url}")
                return secure_url
        except Exception as img_norm_exc:
            logger.warning(f"Image normalization ({ext}->{target_norm_fmt}) skipped ({img_norm_exc}); falling back to standard/raw upload...")
            if hasattr(file_data, "seek"):
                try:
                    file_data.seek(0)
                except Exception:
                    pass

    # Strategy 1: Attempt standard upload (default: resource_type='auto')
    try:
        response = cloudinary.uploader.upload(file_data, **upload_options)
        secure_url = response.get("secure_url")
        if secure_url and is_valid_cloudinary_url(secure_url):
            logger.info(
                f"Successfully uploaded to Cloudinary: {secure_url} (type={response.get('resource_type')})"
            )
            return secure_url
        elif secure_url:
            logger.error(f"Cloudinary upload returned invalid/untrusted URL: {secure_url}")
    except Exception as exc:
        logger.warning(
            f"Cloudinary primary upload attempt failed ({exc}). Retrying with resource_type='raw'..."
        )

    # Strategy 2: Fallback to raw binary storage if auto-transcoder failed (e.g. unsupported audio/video codec)
    if resource_type == "auto":
        if hasattr(file_data, "seek"):
            try:
                file_data.seek(0)
            except Exception:
                pass

        try:
            fallback_options = dict(upload_options)
            fallback_options["resource_type"] = "raw"
            response = cloudinary.uploader.upload(file_data, **fallback_options)
            secure_url = response.get("secure_url")
            if secure_url and is_valid_cloudinary_url(secure_url):
                logger.info(
                    f"Cloudinary fallback (raw) upload succeeded: {secure_url}"
                )
                return secure_url
            elif secure_url:
                logger.error(f"Cloudinary fallback upload returned invalid/untrusted URL: {secure_url}")
        except Exception as fallback_exc:
            logger.error(
                f"Cloudinary fallback (raw) upload also failed: {fallback_exc}",
                exc_info=True,
            )

    return None


def upload_audio(
    file_data: Any,
    folder: str = "eventora/submissions",
    filename: Optional[str] = None,
) -> Optional[str]:
    """
    Upload any audio/music file (MP3, WAV, M4A, AAC, OGG, OPUS, WhatsApp Audio, AMR, FLAC, WMA)
    to Cloudinary and transcode to universal MP3 (`format="mp3"`, `audio_codec="mp3"`) so every
    browser (macOS Safari, iOS Safari, Chrome, Android) plays it seamlessly in `<audio>` controls.
    Falls back safely if transcoding is unavailable for an exotic codec.
    """
    if not settings.CLOUDINARY_CLOUD_NAME or not settings.CLOUDINARY_API_KEY:
        logger.error("Cloudinary credentials not configured in settings.")
        return None

    # Ensure raw bytes/bytearray are seekable streams across multi-strategy fallbacks
    stream = io.BytesIO(file_data) if isinstance(file_data, (bytes, bytearray)) else file_data

    clean_filename = os.path.basename(filename) if filename else None
    base_options: dict[str, Any] = {
        "folder": folder,
        "resource_type": "video",
    }
    if clean_filename:
        base_options["use_filename"] = True
        base_options["unique_filename"] = True
        base_options["filename_override"] = clean_filename

    # Strategy 1: Transcode uploaded audio (WhatsApp .opus/.ogg/.aac/.m4a/.amr/etc.) into universal MP3
    try:
        if hasattr(stream, "seek"):
            try:
                stream.seek(0)
            except Exception:
                pass
        transcode_opts = {
            **base_options,
            "format": "mp3",
            "audio_codec": "mp3",
        }
        response = cloudinary.uploader.upload(stream, **transcode_opts)
        secure_url = response.get("secure_url")
        if secure_url and is_valid_cloudinary_url(secure_url):
            logger.info(f"Audio uploaded & normalized to MP3 on Cloudinary: {secure_url}")
            return secure_url
    except Exception as exc:
        logger.warning(f"Cloudinary MP3 normalization skipped ({exc}); retrying native video/audio upload...")

    # Strategy 1b: Transcode to MP3 without explicit audio_codec constraint (for exotic MPEG/video streams)
    try:
        if hasattr(stream, "seek"):
            try:
                stream.seek(0)
            except Exception:
                pass
        transcode_fallback_opts = {
            **base_options,
            "format": "mp3",
        }
        response = cloudinary.uploader.upload(stream, **transcode_fallback_opts)
        secure_url = response.get("secure_url")
        if secure_url and is_valid_cloudinary_url(secure_url):
            logger.info(f"Audio/video normalized to MP3 via format=mp3 on Cloudinary: {secure_url}")
            return secure_url
    except Exception as exc:
        logger.warning(f"Cloudinary format=mp3 fallback skipped ({exc}); retrying native video/audio upload...")

    # Strategy 2: Native video/audio resource upload with derived MP3 delivery URL
    try:
        if hasattr(stream, "seek"):
            try:
                stream.seek(0)
            except Exception:
                pass
        response = cloudinary.uploader.upload(stream, **base_options)
        public_id = response.get("public_id")
        if public_id:
            mp3_url, _ = cloudinary.utils.cloudinary_url(
                public_id,
                resource_type="video",
                format="mp3",
                audio_codec="mp3",
                secure=True,
            )
            if mp3_url and is_valid_cloudinary_url(mp3_url):
                logger.info(f"Derived playable MP3 URL from native Cloudinary upload: {mp3_url}")
                return mp3_url
        secure_url = response.get("secure_url")
        if secure_url and is_valid_cloudinary_url(secure_url):
            return secure_url
    except Exception as exc:
        logger.warning(f"Cloudinary native audio upload failed ({exc}); falling back to raw storage...")

    # Strategy 3: Ultimate fallback to raw storage
    return upload_image(stream, folder=folder, resource_type="raw", filename=filename)


def upload_video(
    file_data: Any,
    folder: str = "eventora/submissions/videos",
    filename: Optional[str] = None,
) -> Optional[str]:
    """
    Upload a direct video file (.mp4, .mov, .avi, .mkv, .wmv, .flv, .rmvb, etc.) to Cloudinary
    using `resource_type="video"` (and chunked `upload_large` for files over 20 MB).
    Ensures non-browser-native containers (.avi, .mkv, .wmv, .flv, .mov, etc.) are transcoded
    to browser-playable MP4 (or delivered with an on-the-fly `.mp4` Cloudinary transformation URL)
    and never degrades to an unplayable `resource_type="raw"` binary.
    """
    if not settings.CLOUDINARY_CLOUD_NAME or not settings.CLOUDINARY_API_KEY:
        logger.error("Cloudinary credentials not configured in settings.")
        return None

    size_bytes = 0
    if isinstance(file_data, (bytes, bytearray)):
        size_bytes = len(file_data)
        stream = io.BytesIO(file_data)
    else:
        stream = file_data
        if hasattr(stream, "seek") and hasattr(stream, "tell"):
            try:
                cur_pos = stream.tell()
                stream.seek(0, io.SEEK_END)
                size_bytes = stream.tell()
                stream.seek(cur_pos)
            except Exception:
                size_bytes = 0

    clean_filename = os.path.basename(filename) if filename else None
    ext = os.path.splitext(clean_filename or "")[1].lower()
    web_native_video_exts = {".mp4", ".webm", ".m4v"}
    needs_mp4_transcode = bool(ext) and ext not in web_native_video_exts

    video_options: dict[str, Any] = {
        "folder": folder,
        "resource_type": "video",
    }
    if clean_filename:
        video_options["use_filename"] = True
        video_options["unique_filename"] = True
        video_options["filename_override"] = clean_filename

    # Strategy 1: For small/medium non-MP4 containers (.avi/.mkv/.wmv/.flv/.mov), transcode to MP4 on upload
    if needs_mp4_transcode and size_bytes <= 20 * 1024 * 1024:
        try:
            if hasattr(stream, "seek"):
                try:
                    stream.seek(0)
                except Exception:
                    pass
            mp4_opts = {
                **video_options,
                "format": "mp4",
                "video_codec": "auto",
            }
            response = cloudinary.uploader.upload(stream, **mp4_opts)
            secure_url = response.get("secure_url")
            if secure_url and is_valid_cloudinary_url(secure_url):
                logger.info(f"Video ({ext}) transcoded to playable MP4 on Cloudinary: {secure_url}")
                return secure_url
        except Exception as exc:
            logger.warning(f"Cloudinary synchronous MP4 transcode skipped for {ext} ({exc}); uploading native video...")

    # Strategy 2: Native Cloudinary video upload (chunked for > 20 MB), returning MP4 delivery URL when non-native
    try:
        if hasattr(stream, "seek"):
            try:
                stream.seek(0)
            except Exception:
                pass
        if size_bytes > 20 * 1024 * 1024 and hasattr(cloudinary.uploader, "upload_large"):
            response = cloudinary.uploader.upload_large(
                stream,
                chunk_size=6 * 1024 * 1024,
                **video_options,
            )
        else:
            response = cloudinary.uploader.upload(stream, **video_options)

        public_id = response.get("public_id") if isinstance(response, dict) else None
        if needs_mp4_transcode and public_id:
            mp4_url, _ = cloudinary.utils.cloudinary_url(
                public_id,
                resource_type="video",
                format="mp4",
                video_codec="auto",
                secure=True,
            )
            if mp4_url and is_valid_cloudinary_url(mp4_url):
                logger.info(f"Derived browser-playable MP4 URL from native Cloudinary video: {mp4_url}")
                return mp4_url

        secure_url = response.get("secure_url") if isinstance(response, dict) else None
        if secure_url and is_valid_cloudinary_url(secure_url):
            logger.info(f"Video uploaded to Cloudinary: {secure_url}")
            return secure_url
        elif secure_url:
            logger.error(f"Cloudinary video upload returned invalid/untrusted URL: {secure_url}")
    except Exception as exc:
        logger.error(f"Cloudinary video upload failed: {exc}", exc_info=True)

    return None


def extract_cloudinary_asset(url: Optional[str]) -> Optional[Tuple[str, str]]:
    """
    Extract (resource_type, public_id) from a Cloudinary delivery URL so stored media can be deleted.
    Returns None for non-Cloudinary URLs or unparseable paths.
    """
    if not url or not isinstance(url, str):
        return None
    raw = url.strip()
    if "res.cloudinary.com/" not in raw:
        return None
    try:
        parsed = urlparse(raw)
        parts = [p for p in parsed.path.split("/") if p]
        # Expected: /<cloud_name>/<resource_type>/<delivery_type>/[transforms...]/[v1234/]<public_id>[.ext]
        if len(parts) < 4:
            return None
        resource_type = parts[1] if parts[1] in ("image", "video", "raw") else "video"
        if "upload" not in parts[2:4]:
            return None
        upload_idx = parts.index("upload")
        tail = parts[upload_idx + 1 :]
        if not tail:
            return None

        # Drop optional transformation segment(s) before version segment or public_id
        version_idx = next((i for i, seg in enumerate(tail) if re.fullmatch(r"v\d+", seg)), None)
        if version_idx is not None:
            asset_parts = tail[version_idx + 1 :]
        else:
            # Skip known transformation prefixes like ac_mp3, f_mp3,q_auto
            asset_parts = list(tail)
            while len(asset_parts) > 1 and ("," in asset_parts[0] or re.match(r"^(ac|f|q|w|h|c|vc|af|br)_", asset_parts[0])):
                asset_parts.pop(0)

        if not asset_parts:
            return None
        full_public_id = "/".join(asset_parts)
        public_id = full_public_id if resource_type == "raw" else os.path.splitext(full_public_id)[0]
        return (resource_type, public_id) if public_id else None
    except Exception:
        return None


def delete_cloudinary_asset_by_url(url: Optional[str]) -> bool:
    """
    Best-effort deletion of a Cloudinary asset from its secure_url.
    Returns True if Cloudinary confirmed deletion ('ok'), False otherwise.
    """
    if not settings.CLOUDINARY_CLOUD_NAME or not settings.CLOUDINARY_API_KEY:
        return False
    extracted = extract_cloudinary_asset(url)
    if not extracted:
        return False
    resource_type, public_id = extracted
    raw_public_id = public_id
    try:
        parsed_parts = [p for p in urlparse(str(url).strip()).path.split("/") if p]
        if "upload" in parsed_parts:
            tail = parsed_parts[parsed_parts.index("upload") + 1 :]
            v_idx = next((i for i, seg in enumerate(tail) if re.fullmatch(r"v\d+", seg)), None)
            if v_idx is not None and v_idx + 1 < len(tail):
                raw_public_id = "/".join(tail[v_idx + 1 :])
    except Exception:
        raw_public_id = public_id

    try:
        res = cloudinary.uploader.destroy(public_id, resource_type=resource_type, invalidate=True)
        if isinstance(res, dict) and res.get("result") == "ok":
            return True
        # Retry across alternate resource types (preserving extension for raw assets)
        for alt_type in ("raw", "image", "video"):
            if alt_type == resource_type:
                continue
            cand_ids = [raw_public_id, public_id] if alt_type == "raw" and raw_public_id != public_id else [public_id]
            for cid in cand_ids:
                res_alt = cloudinary.uploader.destroy(cid, resource_type=alt_type, invalidate=True)
                if isinstance(res_alt, dict) and res_alt.get("result") == "ok":
                    return True
        return False
    except Exception as exc:
        logger.warning(f"Failed deleting Cloudinary asset {public_id} ({resource_type}): {exc}")
        return False

