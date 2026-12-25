"""Preflight validation for Image-to-Pose uploads."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

from PIL import Image

MAX_POSE_IMAGE_BYTES = 20 * 1024 * 1024
MAX_POSE_IMAGE_PIXELS = 20_000_000
_POSE_IMAGE_FORMATS = ("PNG", "JPEG", "WEBP")
_POSE_IMAGE_WORKERS = ThreadPoolExecutor(max_workers=2)
# The zero-length IEND chunk has a fixed CRC, which Pillow's verify() skips.
_PNG_END_CHUNK = b"\x00\x00\x00\x00IEND\xae\x42\x60\x82"


def validate_pose_image(content: bytes) -> None:
    """Raise ValueError for an unsupported pose image before submitting a job."""
    if not isinstance(content, bytes):
        raise ValueError("Pass the pose image content as bytes.")
    if not content or len(content) > MAX_POSE_IMAGE_BYTES:
        raise ValueError("Choose a nonempty pose image of at most 20 MiB.")

    size_message = "Choose a pose image of at most 20 megapixels."
    try:
        with Image.open(BytesIO(content), formats=_POSE_IMAGE_FORMATS) as image:
            if image.width * image.height > MAX_POSE_IMAGE_PIXELS:
                raise ValueError(size_message)
            is_animated = getattr(image, "is_animated", False)
            if is_animated or image.get_format_mimetype() == "image/apng":
                raise ValueError(
                    "Choose a still pose image. Export one frame as PNG, JPEG, or WebP."
                )
            if image.format != "PNG":
                image.load()
                return
            if not content.endswith(_PNG_END_CHUNK):
                raise OSError("Missing or invalid PNG end chunk")
            # PNG verification checks chunk integrity. Loading checks the pixel data.
            image.verify()
        with Image.open(BytesIO(content), formats=("PNG",)) as image:
            image.load()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError(size_message) from None
    except (OSError, SyntaxError):
        raise ValueError("Choose a readable PNG, JPEG, or WebP pose image.") from None


async def validate_pose_image_async(content: bytes) -> None:
    """Run pose preflight without blocking the event loop or decoding unbounded parallel images."""
    await asyncio.get_running_loop().run_in_executor(
        _POSE_IMAGE_WORKERS, validate_pose_image, content
    )
