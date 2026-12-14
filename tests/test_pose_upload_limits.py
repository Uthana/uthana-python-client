from pathlib import Path
from unittest.mock import AsyncMock, mock_open, patch

import pytest

from uthana.modules import itp


@pytest.fixture
def poses(monkeypatch: pytest.MonkeyPatch) -> itp.ItpModule:
    monkeypatch.setattr(itp, "MAX_IMAGE_BYTES", 4)
    return itp.ItpModule(AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["text", 42, bytearray(b"1234"), b"", b"12345"])
async def test_invalid_pose_bytes_never_submit(poses: itp.ItpModule, content: object) -> None:
    with pytest.raises(ValueError):
        await poses.create_from_bytes("pose.png", content=content)
    poses._client._graphql.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"", b"12345"])
async def test_invalid_pose_files_never_submit(
    poses: itp.ItpModule, tmp_path: Path, content: bytes
) -> None:
    path = tmp_path / "pose.png"
    path.write_bytes(content)
    with pytest.raises(ValueError):
        await poses.create(path)
    poses._client._graphql.assert_not_called()


@pytest.mark.asyncio
async def test_pose_upload_limit_is_inclusive(poses: itp.ItpModule) -> None:
    content = b"1234"
    await poses.create_from_bytes("pose.png", content=content)
    source = mock_open(read_data=content)
    with patch.object(Path, "open", source):
        await poses.create(Path("pose.png"))
    source().read.assert_called_once_with(itp.MAX_IMAGE_BYTES + 1)
    submissions = poses._client._graphql.await_args_list
    assert [call.kwargs["upload"] for call in submissions] == [("pose.png", content)] * 2
