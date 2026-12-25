import json
from base64 import b64decode
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, mock_open, patch

import pytest
from PIL import Image

from uthana import MAX_POSE_IMAGE_BYTES, pose_image, validate_pose_image
from uthana.modules.itp import ItpModule

_IMAGES = json.loads(Path(__file__).with_name("fixtures").joinpath("pose-images.json").read_text())


@pytest.fixture
def poses() -> ItpModule:
    return ItpModule(AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content", ["text", 42, bytearray(b"1234"), b"", b"\0" * (MAX_POSE_IMAGE_BYTES + 1)]
)
async def test_invalid_pose_bytes_never_submit(poses: ItpModule, content: object) -> None:
    with pytest.raises(ValueError):
        await poses.create_from_bytes("pose.png", content=content)
    poses._client._graphql.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"", b"12345"])
async def test_invalid_pose_files_never_submit(
    poses: ItpModule, tmp_path: Path, content: bytes
) -> None:
    path = tmp_path / "pose.png"
    path.write_bytes(content)
    with pytest.raises(ValueError):
        await poses.create(path)
    poses._client._graphql.assert_not_called()


@pytest.mark.asyncio
async def test_pose_upload_limit_is_inclusive(
    poses: ItpModule, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b64decode(_IMAGES["png"])
    monkeypatch.setattr(pose_image, "MAX_POSE_IMAGE_BYTES", len(content))
    await poses.create_from_bytes("pose.png", content=content)
    source = mock_open(read_data=content)
    with patch.object(Path, "open", source):
        await poses.create(Path("pose.png"))
    source().read.assert_called_once_with(MAX_POSE_IMAGE_BYTES + 1)
    submissions = poses._client._graphql.await_args_list
    assert [call.kwargs["upload"] for call in submissions] == [("pose.png", content)] * 2


@pytest.mark.parametrize("format", ["png", "jpeg", "webp"])
def test_accepts_supported_stills(format: str) -> None:
    validate_pose_image(b64decode(_IMAGES[format]))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fixture", "message"),
    [
        ("gif", "readable"),
        ("animatedPng", "Export one frame"),
        ("animatedWebp", "Export one frame"),
    ],
)
async def test_unsupported_images_never_submit(
    poses: ItpModule, fixture: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        await poses.create_from_bytes("pose.png", content=b64decode(_IMAGES[fixture]))
    poses._client._graphql.assert_not_called()


@pytest.mark.parametrize("width", [5000, 5001])
def test_pose_pixel_limit(width: int) -> None:
    content = BytesIO()
    Image.new("1", (width, 4000)).save(content, format="PNG")
    if width == 5000:
        validate_pose_image(content.getvalue())
    else:
        with pytest.raises(ValueError, match="20 megapixels"):
            validate_pose_image(content.getvalue())
