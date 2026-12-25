"""Preflight validation for Image-to-Pose uploads."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from struct import unpack_from
from xml.etree import ElementTree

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
_HDR_GAIN_MAP_VERSION = "{http://ns.adobe.com/hdr-gain-map/1.0/}Version"
_XMP_CONTAINER_NAMESPACE = "{http://ns.google.com/photos/1.0/container/}"
_XMP_SEMANTIC = "{http://ns.google.com/photos/1.0/container/item/}Semantic"
_ISO_GAIN_MAP_HEADER = b"urn:iso:std:iso:ts:21496:-1\x00"


@dataclass
class _JpegMetadata:
    has_xmp_gain_map: bool = False
    has_iso_gain_map: bool = False
    mpf: tuple[int, int, int] | None = None


def _mpf_image_spans(content: bytes, start: int, end: int) -> tuple[int, int, int] | None:
    # MPF is a TIFF directory. MPEntry holds two 16-byte records for a primary and its gain map.
    byte_order = {b"II": "<", b"MM": ">"}.get(content[start : start + 2])
    if byte_order is None or end - start < 8:
        return None
    magic, pointer = unpack_from(f"{byte_order}HI", content, start + 2)
    directory = start + pointer
    if magic != 42 or pointer < 8 or directory + 2 > end:
        return None
    (count,) = unpack_from(f"{byte_order}H", content, directory)
    first = directory + 2
    last = first + 12 * count
    if last > end:
        return None
    image_count = None
    spans = None
    for offset in range(first, last, 12):
        tag, kind, size, pointer = unpack_from(f"{byte_order}HHII", content, offset)
        if tag == 0xB001 and kind == 4 and size == 1:
            # NumberOfImages is stored in the value field.
            image_count = pointer
        if (
            tag == 0xB002
            and kind == 7
            and size == 32
            and pointer >= 8
            and start + pointer + size <= end
        ):
            entries = start + pointer
            primary_length, primary_offset = unpack_from(f"{byte_order}II", content, entries + 4)
            if primary_offset != 0:
                return None
            length, relative_offset = unpack_from(f"{byte_order}II", content, entries + 20)
            auxiliary = start + relative_offset
            spans = primary_length, auxiliary, auxiliary + length
    return spans if image_count == 2 else None


def _read_jpeg_metadata(
    content: bytes, marker: int, start: int, end: int, metadata: _JpegMetadata, *, primary: bool
) -> None:
    if marker == 0xE1 and content.startswith(_XMP_HEADER, start, end):
        metadata.has_xmp_gain_map |= _has_xmp_gain_map_metadata(
            content[start + len(_XMP_HEADER) : end], primary=primary
        )
    elif marker == 0xE2:
        if content.startswith(_ISO_GAIN_MAP_HEADER, start, end):
            metadata.has_iso_gain_map |= _has_iso_gain_map_metadata(
                content, start + len(_ISO_GAIN_MAP_HEADER), end, primary=primary
            )
        elif content.startswith(b"MPF\x00", start, end):
            metadata.mpf = _mpf_image_spans(content, start + 4, end)


def _has_iso_gain_map_metadata(content: bytes, start: int, end: int, *, primary: bool) -> bool:
    # The primary stores only the minimum and writer versions.
    if end - start < 4 or not content.startswith(b"\x00\x00", start, end):
        return False
    if primary:
        return True
    values = start + 5
    if values > end:
        return False
    flags = content[start + 4]
    channels = 3 if flags & 0x80 else 1
    fractions = 2 + 5 * channels  # Two headroom values and five values per channel.
    if flags & 0x08:  # Legacy representation with one shared denominator.
        return end - values >= 4 + fractions * 4 and unpack_from(">I", content, values)[0] != 0
    return end - values >= fractions * 8 and all(
        unpack_from(">I", content, values + 8 * index + 4)[0] != 0 for index in range(fractions)
    )


def _has_xmp_gain_map_metadata(packet: bytes, *, primary: bool) -> bool:
    try:
        text = packet.decode("utf-8")
        if "<!DOCTYPE" in text:
            return False
        root = ElementTree.fromstring(text)
    except (ElementTree.ParseError, UnicodeDecodeError):
        return False
    has_version = any(
        element.get(_HDR_GAIN_MAP_VERSION, "").strip() == "1.0"
        or (element.tag == _HDR_GAIN_MAP_VERSION and (element.text or "").strip() == "1.0")
        for element in root.iter()
    )
    if not has_version or not primary:
        return has_version
    return any(
        (item.get(_XMP_SEMANTIC) or item.findtext(_XMP_SEMANTIC) or "").strip() == "GainMap"
        for directory in root.iter(f"{_XMP_CONTAINER_NAMESPACE}Directory")
        for item in directory.iter(f"{_XMP_CONTAINER_NAMESPACE}Item")
    )


def _reset_pose_workers_after_fork() -> None:
    global _POSE_IMAGE_WORKERS
    _POSE_IMAGE_WORKERS = ThreadPoolExecutor(max_workers=2)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_pose_workers_after_fork)


def _read_jpeg_picture(content: bytes, start: int, metadata: _JpegMetadata) -> tuple[int, bool]:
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
        if marker in (0xE1, 0xE2):
            _read_jpeg_metadata(
                content, marker, offset + 2, offset + length, metadata, primary=start == 0
            )
        offset += length
        is_in_scan = marker == 0xDA
    return offset, False


def _has_single_jpeg_image(content: bytes, *, is_animated: bool) -> bool:
    primary = _JpegMetadata()
    offset, is_complete = _read_jpeg_picture(content, 0, primary)
    if not is_complete:
        return False
    # Ultra HDR storage includes MPF. Match its entries to complete JPEGs.
    # https://developer.android.com/media/platform/hdr-image-format#mpf_storage_of_the_gain_map
    mpf = primary.mpf if primary.has_xmp_gain_map or primary.has_iso_gain_map else None
    if mpf and mpf[0] != offset:
        return False
    if is_animated and mpf is None:
        raise ValueError(_ANIMATION_ERROR)
    while (next_start := content.find(b"\xff\xd8", offset)) != -1:
        # Resume past parsed segments, including any embedded thumbnails.
        candidate = _JpegMetadata()
        offset, is_complete = _read_jpeg_picture(content, next_start, candidate)
        if is_complete:
            matches_gain_map_format = (primary.has_xmp_gain_map and candidate.has_xmp_gain_map) or (
                primary.has_iso_gain_map and candidate.has_iso_gain_map
            )
            if not matches_gain_map_format or mpf is None or mpf[1:] != (next_start, offset):
                return False
            # Pose inference uses the primary pixels. Check the gain map's container only.
            mpf = None
    return mpf is None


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
            is_animated = bool(getattr(image, "is_animated", False))
            if isinstance(image, JpegImageFile):
                if not _has_single_jpeg_image(content, is_animated=is_animated):
                    raise ValueError(_FORMAT_ERROR)
            elif is_animated or image.get_format_mimetype() == "image/apng":
                raise ValueError(_ANIMATION_ERROR)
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
