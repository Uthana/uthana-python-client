"""Preflight validation for Image-to-Pose uploads."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

from anyio import CapacityLimiter, to_thread
from anyio.lowlevel import RunVar, checkpoint_if_cancelled
from PIL import Image
from PIL.JpegImagePlugin import JpegImageFile

MAX_POSE_IMAGE_BYTES = 20 * 1024 * 1024
MAX_POSE_IMAGE_PIXELS = 20_000_000
_POSE_IMAGE_FORMATS = ("PNG", "JPEG", "WEBP")
_POSE_IMAGE_WORKERS = ThreadPoolExecutor(max_workers=2)
_POSE_IMAGE_WAITERS = RunVar[CapacityLimiter]("pose_image_waiters")
# The zero-length IEND chunk has a fixed CRC, which Pillow's verify() skips.
_PNG_END_CHUNK = b"\x00\x00\x00\x00IEND\xae\x42\x60\x82"
_PIXEL_LIMIT_ERROR = "Choose a pose image of at most 20 megapixels."
_ANIMATION_ERROR = "Choose a still pose image. Export one frame as PNG, JPEG, or WebP."
_FORMAT_ERROR = "Choose a readable PNG, JPEG, or WebP pose image."
_XMP_HEADER = b"http://ns.adobe.com/xap/1.0/\x00"
_HDR_GAIN_MAP_NAMESPACE = b"http://ns.adobe.com/hdr-gain-map/1.0/"
_ISO_GAIN_MAP_HEADER = b"urn:iso:std:iso:ts:21496:-1\x00"


def _reset_pose_workers_after_fork() -> None:
    global _POSE_IMAGE_WORKERS
    _POSE_IMAGE_WORKERS = ThreadPoolExecutor(max_workers=2)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_pose_workers_after_fork)


def _read_jpeg_picture(content: bytes, start: int) -> tuple[int, bool]:
    # Walk past metadata and through each scan so the marker belongs to this picture.
    offset = start + 2
    is_in_scan = False
    has_frame = False
    has_scan_data = False
    while offset < len(content):
        if is_in_scan:
            next_marker = content.find(b"\xff", offset)
            if next_marker == -1:
                return len(content), False
            has_scan_data |= next_marker > offset
            offset = next_marker
        if content[offset] != 0xFF:
            return offset, False
        marker_start = offset
        while offset < len(content) and content[offset] == 0xFF:
            offset += 1
        if offset == len(content):
            return offset, False
        marker = content[offset]
        offset += 1
        if is_in_scan and (marker == 0x00 or 0xD0 <= marker <= 0xD7):
            has_scan_data |= marker == 0x00
            continue  # Escaped scan data or a restart marker.
        if marker == 0xD9:
            return offset, has_scan_data
        if marker == 0xD8:
            return marker_start, False
        if marker == 0x00:
            return offset, False
        if marker == 0x01:
            continue  # Standalone temporary marker.
        if offset + 2 > len(content):
            return offset, False
        length = int.from_bytes(content[offset : offset + 2], "big")
        if length < 2 or offset + length > len(content):
            return offset, False
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if length < 11 or length != 8 + 3 * content[offset + 7]:
                return offset, False
            has_frame = True
        if marker == 0xDA and (
            not has_frame or length < 8 or length != 6 + 2 * content[offset + 2]
        ):
            return offset, False
        offset += length
        is_in_scan = marker == 0xDA
    return offset, False


def _has_single_jpeg_image(content: bytes, *, has_gain_map: bool) -> bool:
    offset, is_complete = _read_jpeg_picture(content, 0)
    if not is_complete:
        return False
    while (next_start := content.find(b"\xff\xd8", offset)) != -1:
        # Resume past parsed segments, including any embedded thumbnails.
        offset, is_complete = _read_jpeg_picture(content, next_start)
        if is_complete:
            if not has_gain_map:
                return False
            has_gain_map = False
    return True


def _has_jpeg_gain_map(image: JpegImageFile) -> bool:
    return any(
        (
            marker == "APP1"
            and metadata.startswith(_XMP_HEADER)
            and _HDR_GAIN_MAP_NAMESPACE in metadata
            and b"GainMap" in metadata
        )
        or (marker == "APP2" and metadata.startswith(_ISO_GAIN_MAP_HEADER))
        for marker, metadata in image.applist
    )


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
            has_gain_map = isinstance(image, JpegImageFile) and _has_jpeg_gain_map(image)
            is_animated = getattr(image, "is_animated", False) and not has_gain_map
            if is_animated or image.get_format_mimetype() == "image/apng":
                raise ValueError(_ANIMATION_ERROR)
            if isinstance(image, JpegImageFile) and not _has_single_jpeg_image(
                content, has_gain_map=has_gain_map
            ):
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


def _wait_for_pose_worker(content: bytes) -> None:
    _POSE_IMAGE_WORKERS.submit(validate_pose_image, content).result()


async def _validate_pose_image_on_asyncio(
    loop: asyncio.AbstractEventLoop, limiter: CapacityLimiter, content: bytes
) -> None:
    slot = object()
    await limiter.acquire_on_behalf_of(slot)
    try:
        work = loop.run_in_executor(_POSE_IMAGE_WORKERS, validate_pose_image, content)
    except BaseException:
        limiter.release_on_behalf_of(slot)
        raise

    def release_slot(completed: asyncio.Future[None]) -> None:
        limiter.release_on_behalf_of(slot)
        if not completed.cancelled():
            completed.exception()

    work.add_done_callback(release_slot)
    # Shielding keeps the admission slot with the work, even after caller cancellation.
    await asyncio.shield(work)


async def validate_pose_image_async(content: bytes) -> None:
    """Run pose preflight without blocking the event loop or decoding unbounded parallel images."""
    limiter = _POSE_IMAGE_WAITERS.get(None)
    if limiter is None:
        limiter = CapacityLimiter(2)
        _POSE_IMAGE_WAITERS.set(limiter)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        await _validate_pose_image_on_asyncio(loop, limiter, content)
        return

    # Non-asyncio callers still use the same bounded pool for the actual decode.
    await to_thread.run_sync(_wait_for_pose_worker, content, limiter=limiter)
    await checkpoint_if_cancelled()
