from pathlib import Path
from unittest.mock import AsyncMock, mock_open, patch

import httpx
import pytest

from uthana import Uthana
from uthana.modules import itp
from uthana.types import UthanaError


@pytest.fixture
def poses(monkeypatch: pytest.MonkeyPatch) -> itp.ItpModule:
    monkeypatch.setattr(itp, "MAX_IMAGE_BYTES", 4)
    client = AsyncMock()
    client._graphql.return_value = {"id": "job1"}
    return itp.ItpModule(client)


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


@pytest.mark.parametrize(
    ("filename", "motion_name", "expected"),
    [
        (" .png", None, "pose"),
        ("a" * 201 + ".png", None, "pose"),
        ("a" * 200 + ".png", None, "a" * 200),
        (".png", None, ".png"),
        (" .png", "My pose", "My pose"),
        ("image.png", "", ""),
    ],
)
async def test_pose_name_fallback(
    poses: itp.ItpModule, filename: str, motion_name: str | None, expected: str
) -> None:
    await poses.create_from_bytes(filename, content=b"1234", motion_name=motion_name)
    assert poses._client._graphql.await_args.args[1]["motion_name"] == expected


@pytest.mark.parametrize(
    "job",
    [
        None,
        {},
        {"status": "READY"},
        {"id": " "},
    ],
)
async def test_unpollable_pose_response_is_uncertain(job: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"create_image_to_pose": {"job": job}}})

    client = Uthana("test-key", telemetry=False, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(UthanaError, match="no valid job ID") as failure:
            await client.itp.create_from_bytes("pose.png", content=b"fixture")
        assert failure.value.kind == "uncertain"
    finally:
        client.close()


async def test_pose_timeout_is_uncertain_and_allows_explicit_replay() -> None:
    requests: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.content)
        if len(requests) == 1:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(
            200, json={"data": {"create_image_to_pose": {"job": {"id": "job1", "status": "READY"}}}}
        )

    client = Uthana("test-key", telemetry=False, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(UthanaError, match="not confirmed") as failure:
            await client.itp.create_from_bytes("pose.png", content=b"fixture", request_id="pose-01")
        assert failure.value.kind == "uncertain"
        assert len(requests) == 1
        job = await client.itp.create_from_bytes(
            "pose.png", content=b"fixture", request_id="pose-01"
        )
        assert job == {"id": "job1", "status": "READY"}
        assert all(b'"request_id": "pose-01"' in request for request in requests)
    finally:
        client.close()
