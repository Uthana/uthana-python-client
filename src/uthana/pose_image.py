"""Preflight validation for Image-to-Pose uploads."""

from io import BytesIO

from anyio import CapacityLimiter, to_thread
from anyio.lowlevel import RunVar, checkpoint_if_cancelled
from PIL import Image

MAX_POSE_IMAGE_BYTES = 20 * 1024 * 1024
MAX_POSE_IMAGE_PIXELS = 20_000_000
_POSE_IMAGE_FORMATS = ("PNG", "JPEG", "WEBP")
_POSE_IMAGE_LIMITER = RunVar[CapacityLimiter]("pose_image_limiter")
# The zero-length IEND chunk has a fixed CRC, which Pillow's verify() skips.
_PNG_END_CHUNK = b"\x00\x00\x00\x00IEND\xae\x42\x60\x82"
_PIXEL_LIMIT_ERROR = "Choose a pose image of at most 20 megapixels."
_ANIMATION_ERROR = "Choose a still pose image. Export one frame as PNG, JPEG, or WebP."
_FORMAT_ERROR = "Choose a readable PNG, JPEG, or WebP pose image."


def _jpeg_end(content: bytes, start: int, limit: int) -> int | None:
    # Walk past metadata and through each scan so the marker belongs to this picture.
    offset = start + 2
    is_in_scan = False
    has_scan_data = False
    while offset < limit:
        if is_in_scan:
            next_marker = content.find(b"\xff", offset, limit)
            has_scan_data |= next_marker > offset
            offset = next_marker
        if offset < 0 or content[offset] != 0xFF:
            return None
        while offset < limit and content[offset] == 0xFF:
            offset += 1
        if offset == limit:
            return None
        marker = content[offset]
        offset += 1
        if is_in_scan and (marker == 0x00 or 0xD0 <= marker <= 0xD7):
            has_scan_data |= marker == 0x00
            continue  # Escaped scan data or a restart marker.
        if marker == 0xD9:
            return offset if has_scan_data else None
        if marker in (0x00, 0xD8):
            return None
        if marker == 0x01:
            continue  # Standalone temporary marker.
        if offset + 2 > limit:
            return None
        length = int.from_bytes(content[offset : offset + 2], "big")
        if length < 2 or offset + length > limit:
            return None
        offset += length
        is_in_scan = marker == 0xDA
    return None


def _has_single_jpeg_image(content: bytes) -> bool:
    end = _jpeg_end(content, 0, len(content))
    if end is None:
        return False
    next_start = content.find(b"\xff\xd8", end)
    while next_start != -1:
        following_start = content.find(b"\xff\xd8", next_start + 2)
        # Give each candidate a disjoint window so scanning padding stays linear.
        limit = following_start if following_start != -1 else len(content)
        if _jpeg_end(content, next_start, limit) is not None:
            return False
        next_start = following_start
    return True


def _has_valid_png_end(content: bytes) -> bool:
    offset = 8  # After the PNG signature.
    while offset + 12 <= len(content):
        if content[offset + 4 : offset + 8] == b"IEND":
            return content[offset : offset + 12] == _PNG_END_CHUNK
        chunk_length = int.from_bytes(content[offset : offset + 4], "big")
        offset += chunk_length + 12
    return False


def _webp_dimensions(content: bytes) -> tuple[int, int]:
    # Read the first RIFF chunk. Pillow creates the decode canvas as part of Image.open().
    chunk = content[12:16]
    if chunk == b"VP8X" and len(content) >= 30:
        if content[20] & 0x02:
            raise ValueError(_ANIMATION_ERROR)
        width = int.from_bytes(content[24:27], "little") + 1
        height = int.from_bytes(content[27:30], "little") + 1
        return width, height
    if chunk == b"VP8L" and len(content) >= 25 and content[20] == 0x2F:
        dimensions = int.from_bytes(content[21:25], "little")
        return (dimensions & 0x3FFF) + 1, ((dimensions >> 14) & 0x3FFF) + 1
    if chunk == b"VP8 " and len(content) >= 30 and content[23:26] == b"\x9d\x01\x2a":
        width = int.from_bytes(content[26:28], "little") & 0x3FFF
        height = int.from_bytes(content[28:30], "little") & 0x3FFF
        return width, height
    raise ValueError(_FORMAT_ERROR)


def validate_pose_image(content: bytes) -> None:
    """Raise ValueError for an unsupported pose image before submitting a job."""
    if not isinstance(content, bytes):
        raise ValueError("Pass the pose image content as bytes.")
    if not content or len(content) > MAX_POSE_IMAGE_BYTES:
        raise ValueError("Choose a nonempty pose image of at most 20 MiB.")

    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        width, height = _webp_dimensions(content)
        if width * height > MAX_POSE_IMAGE_PIXELS:
            raise ValueError(_PIXEL_LIMIT_ERROR)

    # shortcut: All formats use the host application's Pillow decode policy.
    try:
        with Image.open(BytesIO(content), formats=_POSE_IMAGE_FORMATS) as image:
            if image.width * image.height > MAX_POSE_IMAGE_PIXELS:
                raise ValueError(_PIXEL_LIMIT_ERROR)
            is_animated = getattr(image, "is_animated", False)
            if is_animated or image.get_format_mimetype() == "image/apng":
                raise ValueError(_ANIMATION_ERROR)
            if image.format == "JPEG" and not _has_single_jpeg_image(content):
                raise ValueError(_FORMAT_ERROR)
            if image.format != "PNG":
                image.load()
                return
            if not _has_valid_png_end(content):
                raise OSError("Missing or invalid PNG end chunk")
            # PNG verification checks chunk integrity. Loading checks the pixel data.
            image.verify()
        with Image.open(BytesIO(content), formats=("PNG",)) as image:
            image.load()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError(_PIXEL_LIMIT_ERROR) from None
    except (OSError, SyntaxError):
        raise ValueError(_FORMAT_ERROR) from None


async def validate_pose_image_async(content: bytes) -> None:
    """Run pose preflight without blocking the event loop or decoding unbounded parallel images."""
    limiter = _POSE_IMAGE_LIMITER.get(None)
    if limiter is None:
        limiter = CapacityLimiter(2)
        _POSE_IMAGE_LIMITER.set(limiter)
    await to_thread.run_sync(validate_pose_image, content, limiter=limiter)
    await checkpoint_if_cancelled()
