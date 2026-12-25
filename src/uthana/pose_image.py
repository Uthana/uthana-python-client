"""Preflight validation for Image-to-Pose uploads."""

from io import BytesIO

from PIL import Image

MAX_POSE_IMAGE_BYTES = 20 * 1024 * 1024
MAX_POSE_IMAGE_PIXELS = 20_000_000
_POSE_IMAGE_FORMATS = ("PNG", "JPEG", "WEBP")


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
            image.verify()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError(size_message) from None
    except (OSError, SyntaxError):
        raise ValueError("Choose a readable PNG, JPEG, or WebP pose image.") from None
