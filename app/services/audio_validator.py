import os
import re
from typing import Optional, Tuple
from fastapi import HTTPException, UploadFile

ALLOWED_AUDIO_EXTENSIONS = {
    ".mp3",
    ".wav",
    ".wave",
    ".m4a",
    ".m4b",
    ".m4r",
    ".aac",
    ".ogg",
    ".oga",
    ".opus",
    ".flac",
    ".wma",
    ".amr",
    ".awb",
    ".aiff",
    ".aif",
    ".caf",
    ".3gp",
    ".3gpp",
    ".webm",
    ".weba",
    ".mka",
    ".mpga",
    ".mp2",
    ".mid",
    ".midi",
}

# Kept as alias for any legacy callers importing ALLOWED_MP3_EXTENSIONS
ALLOWED_MP3_EXTENSIONS = ALLOWED_AUDIO_EXTENSIONS

ALLOWED_AUDIO_MIMES = {
    "audio/mpeg",
    "audio/mp3",
    "audio/x-mpeg",
    "audio/x-mp3",
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/vnd.wave",
    "audio/mp4",
    "audio/mp4a-latm",
    "audio/x-m4a",
    "audio/m4a",
    "audio/aac",
    "audio/x-aac",
    "audio/vnd.dlna.adts",
    "audio/x-hx-aac-adts",
    "audio/ogg",
    "audio/opus",
    "audio/x-opus+ogg",
    "audio/vorbis",
    "audio/flac",
    "audio/x-flac",
    "audio/amr",
    "audio/amr-wb",
    "audio/3gpp",
    "audio/webm",
    "audio/x-ms-wma",
    "audio/aiff",
    "audio/x-aiff",
    "audio/caf",
    "audio/x-caf",
    "application/ogg",
    "application/mp4",
    "application/octet-stream",  # WhatsApp / mobile file pickers often emit octet-stream for .opus/.amr
    "binary/octet-stream",
    "application/x-unknown",
    "application/force-download",
}

YOUTUBE_REGEX = re.compile(
    r"^(https?://)?(www\.|m\.|music\.)?(youtube\.com/(watch\?v=|embed/|shorts/|v/)|youtu\.be/)([a-zA-Z0-9_-]{11})([?&][^\s]*)?$",
    re.IGNORECASE,
)

URL_REGEX = re.compile(
    r"^https?://[^\s/$.?#].[^\s]*$",
    re.IGNORECASE,
)

FORBIDDEN_BINARY_SIGNATURES = [
    (b"%PDF", "PDF document"),
    (b"\x89PNG\r\n\x1a\n", "PNG image"),
    (b"\xff\xd8\xff", "JPEG image"),
    (b"GIF87a", "GIF image"),
    (b"GIF89a", "GIF image"),
    (b"BM", "Bitmap image"),
    (b"MZ", "Windows executable"),
    (b"\x7fELF", "Linux binary executable"),
    (b"PK\x03\x04", "ZIP or Office archive"),
]

# Pure video / multimedia containers (accepted when converting uploaded video tracks into audio/MP3)
STRICT_VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".avi",
    ".mkv",
    ".flv",
    ".wmv",
    ".m4v",
    ".mpeg",
    ".mpg",
    ".mpe",
    ".mpv",
    ".m2v",
    ".mpeg4",
    ".qt",
    ".ts",
    ".mts",
    ".m2ts",
    ".vob",
    ".ogv",
    ".ogm",
    ".3g2",
    ".rmvb",
    ".rm",
    ".asf",
    ".divx",
    ".f4v",
    ".mxf",
}

VIDEO_EXTENSIONS = STRICT_VIDEO_EXTENSIONS | {".webm", ".3gp", ".3gpp"}

MAX_VIDEO_UPLOAD_MB = 95.0

ALLOWED_IMAGE_EXTENSIONS = {
    # Standard & Web
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".avif",
    ".gif",
    ".bmp",
    ".ico",
    ".icns",
    ".wbmp",
    ".jxl",
    ".tiff",
    ".tif",
    # Mobile (iPhone / Android / Samsung)
    ".heic",
    ".heif",
    ".dng",
    # Camera RAW
    ".cr2",
    ".cr3",
    ".nef",
    ".nrw",
    ".arw",
    ".srf",
    ".sr2",
    ".raf",
    ".orf",
    ".rw2",
    ".pef",
    # Vector / Design / Art Documents
    ".svg",
    ".ai",
    ".eps",
    ".pdf",
    ".fig",
    ".psd",
    ".psb",
    ".xcf",
    ".kra",
    ".afphoto",
    ".afdesign",
    # HDR / 3D / Legacy
    ".tga",
    ".targa",
    ".exr",
    ".hdr",
}

MAX_IMAGE_UPLOAD_MB = 50.0

ARCHIVE_ART_EXTENSIONS = {".kra", ".fig"}
PDF_COMPAT_ART_EXTENSIONS = {".pdf", ".ai"}

WEB_UNSAFE_IMAGE_EXTENSIONS = {".svgz"}

_SVG_DANGEROUS_RE = re.compile(
    r"(<\s*script\b|<\s*foreignobject\b|\bon[a-z]+\s*=|javascript\s*:|vbscript\s*:|data\s*:\s*text/html)",
    re.IGNORECASE,
)

ALLOWED_ART_MIMES = {
    "application/pdf",
    "application/postscript",
    "application/illustrator",
    "application/eps",
    "application/x-eps",
    "application/photoshop",
    "application/x-photoshop",
    "image/vnd.adobe.photoshop",
    "image/x-photoshop",
    "image/x-xcf",
    "application/x-krita",
    "image/x-tga",
    "image/x-targa",
    "image/x-exr",
    "image/vnd.radiance",
    "image/x-canon-cr2",
    "image/x-canon-cr3",
    "image/x-nikon-nef",
    "image/x-nikon-nrw",
    "image/x-sony-arw",
    "image/x-sony-srf",
    "image/x-sony-sr2",
    "image/x-fuji-raf",
    "image/x-olympus-orf",
    "image/x-panasonic-rw2",
    "image/x-pentax-pef",
    "image/x-adobe-dng",
    "image/svg+xml",
    "image/svg",
    "image/jxl",
    "image/heic",
    "image/heif",
    "image/heic-sequence",
    "image/heif-sequence",
    "image/avif",
    "image/vnd.wap.wbmp",
    "image/icns",
    "image/x-icon",
    "image/vnd.microsoft.icon",
    "application/octet-stream",
    "binary/octet-stream",
    "application/x-unknown",
    "application/zip",
    "application/x-zip-compressed",
}

CONVERTIBLE_VIDEO_MIMES = {
    "video/mpeg",
    "video/mp4",
    "video/mpeg4",
    "video/quicktime",
    "video/x-msvideo",
    "video/x-matroska",
    "video/webm",
    "video/3gpp",
    "video/3gpp2",
    "video/x-flv",
    "video/x-f4v",
    "video/x-ms-wmv",
    "video/x-ms-asf",
    "video/divx",
    "video/mp2t",
    "video/ogg",
    "application/mxf",
    "application/vnd.rn-realmedia-vbr",
    "application/x-mpegurl",
}


class AudioValidator:
    @staticmethod
    def is_valid_youtube_url(url: str) -> bool:
        """Checks if a URL is a valid YouTube video link."""
        if not url or not isinstance(url, str):
            return False
        clean = url.strip()
        return bool(YOUTUBE_REGEX.match(clean))

    @staticmethod
    async def validate_and_extract_link(file_obj: UploadFile, field_name: str) -> Optional[str]:
        """
        Detects if this upload is a link reference (e.g. YouTube link).
        Returns the extracted URL if valid, or None if it is a regular binary file.
        Raises HTTPException if it is a text link file with an invalid URL.
        """
        filename = (file_obj.filename or "").lower()
        content_type = (file_obj.content_type or "").lower()

        is_link_candidate = (
            filename.endswith("_link.txt")
            or filename.endswith(".link")
            or content_type in ("text/plain", "text/uri-list")
        )

        if not is_link_candidate:
            return None

        # Read content to verify if it contains a web link
        raw_bytes = await file_obj.read()
        await file_obj.seek(0)

        text = raw_bytes.decode("utf-8", errors="ignore").strip()
        if text.startswith("http://") or text.startswith("https://"):
            if not URL_REGEX.match(text):
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid link URL format for '{field_name}'.",
                )
            if "res.cloudinary.com/demo" in text or "cloudinary.com/demo" in text:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid link submitted for '{field_name}'. Fake or demo Cloudinary URLs are strictly prohibited.",
                )
            return text

        # If it was named *_link.txt specifically but does not have a URL
        if filename.endswith("_link.txt") or filename.endswith(".link"):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid link submitted for '{field_name}'. Must be a valid URL starting with http:// or https:// (e.g. YouTube video link).",
            )

        return None

    @classmethod
    async def validate_audio_file(
        cls,
        file_obj: UploadFile,
        field_name: str,
        allow_mp4_audio: bool = False,
        allow_video_to_audio: bool = True,
    ) -> None:
        """
        Validates that the uploaded file is a genuine audio/music recording or a
        video/multimedia container (MPEG, MPG, MP4, MOV, AVI, MKV, WEBM, etc.) that
        can be automatically transcoded into universal MP3 audio:
        1. Checks extension or audio/video MIME type (handling mobile/browser quirks cleanly).
        2. Rejects non-media binary signatures (PDF, PNG, JPG, GIF, BMP, WEBP, ZIP, EXE).
        """
        filename = file_obj.filename or ""
        ext = os.path.splitext(filename)[1].lower()
        ct = (file_obj.content_type or "").split(";")[0].strip().lower()

        can_convert_video = allow_video_to_audio or allow_mp4_audio
        allowed_exts = ALLOWED_AUDIO_EXTENSIONS | (VIDEO_EXTENSIONS if can_convert_video else set())
        is_allowed_ext = ext in allowed_exts
        is_explicit_non_media_mime = (
            ct.startswith("image/")
            or ct.startswith("text/")
            or ct in ("application/pdf", "application/zip", "application/x-zip-compressed", "application/msword")
        )
        is_allowed_mime = (
            ct.startswith("audio/")
            or ct in ALLOWED_AUDIO_MIMES
            or (can_convert_video and (ct.startswith("video/") or ct in CONVERTIBLE_VIDEO_MIMES))
            or (ct in ("video/ogg", "video/3gpp", "video/3gpp2", "video/webm", "video/mp4", "video/quicktime") and is_allowed_ext)
            or (is_allowed_ext and not is_explicit_non_media_mime)
        )

        if not (is_allowed_ext or (not ext and (ct.startswith("audio/") or (can_convert_video and ct.startswith("video/")) or ct in ("application/ogg",)))):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unsupported file '{ext or 'unknown'}' for '{field_name}'. "
                    f"Please upload an audio or video file (MP3, WAV, M4A, AAC, OGG, OPUS, MPEG, MP4, MOV, etc.)."
                ),
            )

        if ct and not is_allowed_mime:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid content type '{file_obj.content_type}' for '{field_name}'. Expected an audio or convertible video file.",
            )

        # Read first 512 bytes for magic byte verification
        header = await file_obj.read(512)
        await file_obj.seek(0)

        if not header:
            raise HTTPException(
                status_code=400,
                detail=f"Uploaded file for '{field_name}' is empty.",
            )

        # Reject known non-media formats
        for sig, label in FORBIDDEN_BINARY_SIGNATURES:
            if header.startswith(sig):
                raise HTTPException(
                    status_code=400,
                    detail=f"Uploaded file for '{field_name}' is a {label}, not an audio or video file.",
                )

        # Reject RIFF WEBP images (allow RIFF WAVE .wav and RIFF AVI video when converting)
        if header.startswith(b"RIFF") and len(header) >= 12:
            riff_type = header[8:12]
            if riff_type == b"WEBP" or (riff_type == b"AVI " and not can_convert_video):
                raise HTTPException(
                    status_code=400,
                    detail=f"Uploaded file for '{field_name}' is a video/image container, not an audio file.",
                )

    @classmethod
    async def validate_mp3_file(cls, file_obj: UploadFile, field_name: str) -> None:
        """Backward-compatible alias that validates any supported audio/music format."""
        await cls.validate_audio_file(file_obj, field_name)

    @classmethod
    async def validate_video_file(
        cls,
        file_obj: UploadFile,
        field_name: str,
        max_size_mb: float = MAX_VIDEO_UPLOAD_MB,
    ) -> None:
        """
        Validates direct video file uploads (.mp4, .mov, .avi, .mkv, .webm, .wmv, .flv, .rmvb, .mxf, etc.):
        1. Enforces supported video extensions or video/* MIME types (including mobile application/octet-stream).
        2. Rejects empty files, spoofed HTML/XML text, PDFs, images, archives, and executables.
        3. Enforces Cloudflare-safe maximum file size (default 95 MB).
        """
        filename = file_obj.filename or ""
        ext = os.path.splitext(filename)[1].lower()
        ct = (file_obj.content_type or "").split(";")[0].strip().lower()

        is_allowed_ext = ext in VIDEO_EXTENSIONS
        is_explicit_non_video_mime = (
            ct.startswith("image/")
            or ct.startswith("text/")
            or ct in (
                "application/pdf",
                "application/zip",
                "application/x-zip-compressed",
                "application/msword",
                "application/json",
            )
        )
        is_allowed_mime = (
            not ct
            or ct.startswith("video/")
            or ct in CONVERTIBLE_VIDEO_MIMES
            or ct in ("application/octet-stream", "binary/octet-stream", "application/x-matroska", "application/mp4")
            or (is_allowed_ext and not is_explicit_non_video_mime)
        )

        if not (is_allowed_ext or (not ext and ct.startswith("video/"))):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unsupported video format '{ext or 'unknown'}' for '{field_name}'. "
                    f"Supported formats: MP4, MOV, AVI, MKV, WEBM, M4V, WMV, FLV, RMVB, ASF, DIVX, F4V, MXF."
                ),
            )

        if ct and (is_explicit_non_video_mime or not is_allowed_mime):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid content type '{file_obj.content_type}' for '{field_name}'. Expected a video file (.mp4, .mov, .avi, .mkv).",
            )

        effective_max_mb = min(float(max_size_mb or MAX_VIDEO_UPLOAD_MB), MAX_VIDEO_UPLOAD_MB)
        file_size = getattr(file_obj, "size", None)
        max_bytes = int(effective_max_mb * 1024 * 1024)
        if isinstance(file_size, int) and file_size > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Video file for '{field_name}' exceeds maximum allowed size of {int(effective_max_mb)} MB.",
            )

        header = await file_obj.read(512)
        await file_obj.seek(0)

        if not header:
            raise HTTPException(
                status_code=400,
                detail=f"Uploaded video file for '{field_name}' is empty.",
            )

        for sig, label in FORBIDDEN_BINARY_SIGNATURES:
            if header.startswith(sig):
                raise HTTPException(
                    status_code=400,
                    detail=f"Uploaded file for '{field_name}' is a {label}, not a valid video file.",
                )

        if header.lstrip().lower().startswith((b"<html", b"<!doctype", b"<script", b"<?xml")):
            raise HTTPException(
                status_code=400,
                detail=f"Uploaded file for '{field_name}' contains HTML/XML markup, not a valid video file.",
            )

        if header.startswith(b"RIFF") and len(header) >= 12:
            riff_type = header[8:12]
            if riff_type in (b"WEBP", b"WAVE"):
                raise HTTPException(
                    status_code=400,
                    detail=f"Uploaded file for '{field_name}' is not a valid video container.",
                )

    @classmethod
    async def validate_image_file(
        cls,
        file_obj: UploadFile,
        field_name: str,
        max_size_mb: float = MAX_IMAGE_UPLOAD_MB,
    ) -> None:
        """
        Validates image/artwork uploads safely across desktop, iPhone, Android, Samsung,
        camera RAW, vector/design tools, and WhatsApp downloads:
        - Accepts all 42 art/image formats including JPG, JPEG, PNG, WEBP, AVIF, GIF,
          HEIC, HEIF, DNG, CR2, CR3, NEF, NRW, ARW, SRF, SR2, RAF, ORF, RW2, PEF,
          SVG (script-sanitized), AI, EPS, PDF, FIG, PSD, PSB, XCF, KRA, AFPHOTO,
          AFDESIGN, TIFF, TIF, BMP, ICO, ICNS, TGA, TARGA, EXR, HDR, JXL, WBMP.
        - Handles empty or generic mobile/WhatsApp MIME types (application/octet-stream).
        - Blocks SVGZ, HTML/script payloads, unsafe SVG active content, executables, and
          unrelated archive files.
        """
        filename = file_obj.filename or ""
        ext = os.path.splitext(filename)[1].lower()
        ct = (file_obj.content_type or "").split(";")[0].strip().lower()

        if ext in WEB_UNSAFE_IMAGE_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Compressed SVGZ files are blocked for security reasons on '{field_name}'. Please upload SVG, PNG, JPG, WEBP, HEIC, PSD, PDF, or another supported art format.",
            )

        is_svg = ext == ".svg" or ct in ("image/svg+xml", "image/svg")
        is_allowed_ext = ext in ALLOWED_IMAGE_EXTENSIONS
        is_allowed_ct = ct.startswith("image/") or ct in ALLOWED_ART_MIMES
        is_generic_mobile_ct = ct in ("", "application/octet-stream", "binary/octet-stream", "application/x-unknown")

        if not (is_allowed_ext or (not ext and ct.startswith("image/"))):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Only image files are allowed for '{field_name}' (unsupported format '{ext or 'unknown'}'). "
                    f"Supported formats include JPG, JPEG, PNG, WEBP, AVIF, GIF, HEIC, HEIF, DNG, "
                    f"RAW (CR2/CR3/NEF/NRW/ARW/SRF/SR2/RAF/ORF/RW2/PEF), SVG, AI, EPS, PDF, FIG, "
                    f"PSD, PSB, XCF, KRA, AFPHOTO, AFDESIGN, TIFF, TIF, BMP, ICO, ICNS, TGA, TARGA, "
                    f"EXR, HDR, JXL, and WBMP."
                ),
            )

        # Allow zip MIME only for archive-backed design formats (.kra, .fig)
        if ct in ("application/zip", "application/x-zip-compressed") and ext not in ARCHIVE_ART_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"ZIP archives are not allowed for '{field_name}'. Please upload a supported image or art file.",
            )

        if ct and not (is_allowed_ct or (is_allowed_ext and is_generic_mobile_ct)):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid image content type '{file_obj.content_type}' for '{field_name}'.",
            )

        effective_max_mb = min(float(max_size_mb or MAX_IMAGE_UPLOAD_MB), MAX_VIDEO_UPLOAD_MB)
        file_size = getattr(file_obj, "size", None)
        max_bytes = int(effective_max_mb * 1024 * 1024)
        if isinstance(file_size, int) and file_size > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Image/art file for '{field_name}' exceeds maximum allowed size of {int(effective_max_mb)} MB.",
            )

        header = await file_obj.read(4096 if is_svg else 512)
        await file_obj.seek(0)

        if not header:
            raise HTTPException(
                status_code=400,
                detail=f"Uploaded image/art file for '{field_name}' is empty.",
            )

        head_stripped = header.lstrip().lower()
        if head_stripped.startswith((b"<html", b"<!doctype html", b"<script")):
            raise HTTPException(
                status_code=400,
                detail=f"Uploaded file for '{field_name}' contains HTML/script markup and is blocked for security reasons.",
            )

        if is_svg:
            full_svg = await file_obj.read(5 * 1024 * 1024)
            await file_obj.seek(0)
            svg_text = full_svg.decode("utf-8", errors="ignore")
            if _SVG_DANGEROUS_RE.search(svg_text):
                raise HTTPException(
                    status_code=400,
                    detail=f"Uploaded SVG for '{field_name}' contains unsafe active scripts or event handlers and was blocked.",
                )
        elif head_stripped.startswith((b"<svg", b"<?xml")) and ext not in {".svg", ".ai", ".eps", ".fig", ".kra", ".afphoto", ".afdesign", ".xmp"}:
            raise HTTPException(
                status_code=400,
                detail=f"Uploaded file for '{field_name}' contains unexpected XML/SVG markup for extension '{ext}'.",
            )

        # Always reject executables
        for sig, label in (
            (b"MZ", "Windows executable"),
            (b"\x7fELF", "Linux binary executable"),
        ):
            if header.startswith(sig):
                raise HTTPException(
                    status_code=400,
                    detail=f"Uploaded file for '{field_name}' is a {label}, not an image or art file.",
                )

        if header.startswith(b"%PDF") and ext not in PDF_COMPAT_ART_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Uploaded file for '{field_name}' is a PDF document, not a '{ext}' image file.",
            )

        if header.startswith(b"PK\x03\x04") and ext not in ARCHIVE_ART_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"Uploaded file for '{field_name}' is a ZIP or Office archive, not a valid art/image file.",
            )
