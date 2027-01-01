import asyncio
import json
import multiprocessing
import struct
from base64 import b64decode
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event, get_ident
from unittest.mock import AsyncMock, mock_open, patch

import httpx
import pytest
import trio
from PIL import Image, ImageFile

from uthana import (
    MAX_POSE_IMAGE_BYTES,
    Uthana,
    pose_image,
    validate_pose_image,
    validate_pose_image_async,
)
from uthana.modules.itp import ItpModule
from uthana.types import Job, UthanaError

_IMAGES = json.loads(Path(__file__).with_name("fixtures").joinpath("pose-images.json").read_text())


@pytest.fixture
def poses() -> ItpModule:
    client = AsyncMock()
    client._graphql.return_value = {"id": "job1"}
    return ItpModule(client)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        "text",
        42,
        bytearray(b"1234"),
        b"",
        pytest.param(b"\0" * (MAX_POSE_IMAGE_BYTES + 1), id="oversized"),
    ],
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


@pytest.mark.parametrize("allow_truncated", [False, True])
async def test_truncated_jpeg_never_submits(
    poses: ItpModule, monkeypatch: pytest.MonkeyPatch, allow_truncated: bool
) -> None:
    monkeypatch.setattr(ImageFile, "LOAD_TRUNCATED_IMAGES", allow_truncated)
    content = b64decode(_IMAGES["jpeg"])[:-8]
    with pytest.raises(ValueError, match="readable PNG, JPEG, or WebP"):
        await poses.create_from_bytes("pose.jpg", content=content)
    poses._client._graphql.assert_not_called()


async def test_jpeg_with_multiple_pictures_never_submits(poses: ItpModule) -> None:
    content = BytesIO()
    first = Image.new("RGB", (8, 8), "orange")
    second = Image.new("RGB", (8, 8), "blue")
    first.save(content, format="MPO", save_all=True, append_images=[second])
    with pytest.raises(ValueError, match="Export one frame"):
        await poses.create_from_bytes("pose.jpg", content=content.getvalue())
    poses._client._graphql.assert_not_called()


@pytest.mark.parametrize("form", ["attribute", "alias", "element"])
async def test_ultra_hdr_jpeg_gain_map_counts_as_one_picture(poses: ItpModule, form: str) -> None:
    content = b64decode(_IMAGES["ultraHdrJpeg"])
    auxiliary = content.rindex(b"\xff\xd8")
    header = b"http://ns.adobe.com/xap/1.0/\x00"
    xmp = content.index(header, auxiliary)
    end = xmp - 2 + int.from_bytes(content[xmp - 2 : xmp], "big")
    start = xmp + len(header)
    packet = content[start:end]
    if form == "alias":
        packet = packet.replace(b"hdrgm", b"gain_")
    elif form == "element":
        packet = packet.replace(b"\n                 ", b"\n ").replace(
            b' hdrgm:Version="1.0">', b"><hdrgm:Version>1.0</hdrgm:Version>"
        )
    content = content[:start] + packet.ljust(end - start) + content[end:]
    await poses.create_from_bytes("pose.jpg", content=content)
    assert poses._client._graphql.await_args.kwargs["upload"] == ("pose.jpg", content)


def test_ultra_hdr_preflight_checks_only_gain_map_structure() -> None:
    content = bytearray(b64decode(_IMAGES["ultraHdrJpeg"]))
    auxiliary = content.rindex(b"\xff\xd8")
    quantization_table = content.index(b"\xff\xdb", auxiliary)
    content[quantization_table + 4] = 0xFF  # Invalid table precision and ID.
    with pytest.raises(OSError):
        with Image.open(BytesIO(content[auxiliary:]), formats=("JPEG",)) as gain_map:
            gain_map.load()
    validate_pose_image(bytes(content))


@pytest.mark.parametrize(("flags", "fractions"), [(0, 7), (0x80, 17), (0x88, 17)])
def test_iso_gain_map_metadata_requires_the_declared_channel_lengths(
    flags: int, fractions: int
) -> None:
    if flags & 0x08:
        values = struct.pack(">I", 1) * (1 + fractions)
    else:
        values = struct.pack(">II", 1, 1) * fractions
    metadata = b"\x00\x00\x00\x00" + bytes([flags]) + values
    assert pose_image._has_iso_gain_map_metadata(metadata, 0, len(metadata), primary=False)
    assert not pose_image._has_iso_gain_map_metadata(metadata, 0, len(metadata) - 1, primary=False)


@pytest.mark.parametrize(
    "variant",
    [
        "shifted",
        "truncated",
        "missing",
        "namespace_only",
        "undeclared_gain_map",
        "missing_index",
        "short_primary",
        "extra_image",
        "mixed_signals",
    ],
)
async def test_jpeg_gain_map_must_match_declared_span(poses: ItpModule, variant: str) -> None:
    content = b64decode(_IMAGES["ultraHdrJpeg"])
    auxiliary = content.rindex(b"\xff\xd8")
    if variant == "shifted":
        content = content[:auxiliary] + b"\x00" + content[auxiliary:]
    elif variant == "truncated":
        content = content[:-8]
    elif variant == "namespace_only":
        content = content[:auxiliary] + content[auxiliary:].replace(
            b'hdrgm:Version="1.0"', b'hdrgm:Unknown="1.0"', 1
        )
    elif variant == "undeclared_gain_map":
        content = (
            content[:auxiliary].replace(b'Item:Semantic="GainMap"', b'Item:Semantic="Unknown"', 1)
            + content[auxiliary:]
        )
    elif variant == "missing_index":
        content = content.replace(b"MPF\x00", b"JUNK", 1)
    elif variant == "short_primary":
        tiff = content.index(b"MPF\x00") + 4
        mp_entry = content.index(b"\x02\xb0", tiff)
        (entries,) = struct.unpack_from("<I", content, mp_entry + 8)
        length = tiff + entries + 4
        content = content[:length] + struct.pack("<I", auxiliary - 1) + content[length + 4 :]
    elif variant == "extra_image":
        tiff = content.index(b"MPF\x00") + 4
        count = content.index(b"\x01\xb0", tiff) + 8
        content = content[:count] + struct.pack("<I", 3) + content[count + 4 :]
    elif variant == "mixed_signals":
        primary_xmp = content.index(b"http://ns.adobe.com/xap/1.0/\x00")
        iso_marker = b"urn:iso:std:iso:ts:21496:-1\x00\x00\x00\x00\x00"
        changed = bytearray(content)
        changed[primary_xmp - 3] = 0xE2
        changed[primary_xmp : primary_xmp + len(iso_marker)] = iso_marker
        content = bytes(changed)
    else:
        content = content[:auxiliary]
    with pytest.raises(ValueError, match="readable PNG, JPEG, or WebP"):
        await poses.create_from_bytes("pose.jpg", content=content)
    poses._client._graphql.assert_not_called()


async def test_jpeg_with_empty_scan_never_submits(poses: ItpModule) -> None:
    content = b64decode(_IMAGES["jpeg"])
    scan_header = content.index(b"\xff\xda") + 2
    scan_data = scan_header + int.from_bytes(content[scan_header : scan_header + 2], "big")
    with pytest.raises(ValueError, match="readable PNG, JPEG, or WebP"):
        await poses.create_from_bytes("pose.jpg", content=content[:scan_data] + b"\xff\xd9")
    poses._client._graphql.assert_not_called()


async def test_second_jpeg_after_incidental_marker_never_submits(poses: ItpModule) -> None:
    image = b64decode(_IMAGES["jpeg"])
    thumbnail = image[:-8]
    # EXIF IFD1 points to an incomplete thumbnail inside the complete second picture.
    tiff = b"II" + struct.pack("<HIHIH", 42, 8, 0, 14, 2)
    tiff += struct.pack("<HHIIHHIII", 0x0201, 4, 1, 44, 0x0202, 4, 1, len(thumbnail), 0)
    exif = b"Exif\x00\x00" + tiff + thumbnail
    second = image[:2] + b"\xff\xe1" + (len(exif) + 2).to_bytes(2, "big") + exif + image[2:]
    content = image + b"\x00\xff\xd8padding" + second
    with pytest.raises(ValueError, match="readable PNG, JPEG, or WebP"):
        await poses.create_from_bytes("pose.jpg", content=content)
    poses._client._graphql.assert_not_called()


@pytest.mark.parametrize("image_format", ["jpeg", "png"])
async def test_complete_image_with_trailing_padding_submits(
    poses: ItpModule, image_format: str
) -> None:
    content = b64decode(_IMAGES[image_format]) + b"\x00\x00\xff\xd8padding"
    filename = f"pose.{image_format}"
    await poses.create_from_bytes(filename, content=content)
    assert poses._client._graphql.await_args.kwargs["upload"] == (filename, content)


async def test_jpeg_with_frameless_trailing_scan_submits(poses: ItpModule) -> None:
    image = b64decode(_IMAGES["jpeg"])
    content = image + b"\xff\xd8" + image[image.index(b"\xff\xda") :]
    await poses.create_from_bytes("pose.jpg", content=content)
    assert poses._client._graphql.await_args.kwargs["upload"] == ("pose.jpg", content)


@pytest.mark.parametrize("chunk", [b"IDAT", b"IEND"])
async def test_png_with_damaged_chunk_crc_never_submits(poses: ItpModule, chunk: bytes) -> None:
    content = bytearray(b64decode(_IMAGES["png"]))
    chunk_type = content.index(chunk)
    chunk_length = int.from_bytes(content[chunk_type - 4 : chunk_type], "big")
    content[chunk_type + 4 + chunk_length] ^= 1
    with pytest.raises(ValueError, match="readable PNG, JPEG, or WebP"):
        await poses.create_from_bytes("pose.png", content=bytes(content))
    poses._client._graphql.assert_not_called()


async def test_pose_validation_runs_off_event_loop(
    poses: ItpModule, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller_thread = get_ident()

    def validate(content: bytes) -> None:
        assert get_ident() != caller_thread
        validate_pose_image(content)

    monkeypatch.setattr(pose_image, "validate_pose_image", validate)
    await poses.create_from_bytes("pose.png", content=b64decode(_IMAGES["png"]))
    poses._client._graphql.assert_awaited_once()


def test_pose_upload_supports_trio(poses: ItpModule) -> None:
    content = b64decode(_IMAGES["png"])

    async def upload() -> Job:
        return await poses.create_from_bytes("pose.png", content=content)

    assert trio.run(upload) == {"id": "job1"}
    poses._client._graphql.assert_awaited_once()


def _validate_in_child(content: bytes) -> None:
    asyncio.run(validate_pose_image_async(content))


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="needs fork")
def test_pose_validation_workers_are_available_after_fork() -> None:
    content = b64decode(_IMAGES["png"])
    both_workers = Barrier(2, timeout=5)

    def wait_for_other_worker(_: bytes) -> None:
        both_workers.wait()

    async def start_workers() -> None:
        await asyncio.gather(validate_pose_image_async(content), validate_pose_image_async(content))

    with patch.object(pose_image, "validate_pose_image", wait_for_other_worker):
        asyncio.run(start_workers())

    worker = multiprocessing.get_context("fork").Process(target=_validate_in_child, args=(content,))
    worker.start()
    worker.join(5)
    if worker.is_alive():
        worker.terminate()
        worker.join()
    assert worker.exitcode == 0


async def test_cancelled_pose_validation_keeps_its_worker_until_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    started = {content: asyncio.Event() for content in (b"first", b"second", b"third")}
    release = Event()

    def validate(content: bytes) -> None:
        loop.call_soon_threadsafe(started[content].set)
        if content != b"third":
            assert release.wait(5)

    monkeypatch.setattr(pose_image, "validate_pose_image", validate)
    tasks = [
        asyncio.create_task(validate_pose_image_async(content)) for content in (b"first", b"second")
    ]
    try:
        await asyncio.wait_for(started[b"first"].wait(), 5)
        await asyncio.wait_for(started[b"second"].wait(), 5)
        with patch.object(
            pose_image._POSE_IMAGE_WORKERS, "submit", wraps=pose_image._POSE_IMAGE_WORKERS.submit
        ) as submit:
            queued = asyncio.create_task(validate_pose_image_async(b"third"))
            await asyncio.sleep(0)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            submit.assert_not_called()
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        tasks.append(asyncio.create_task(validate_pose_image_async(b"third")))
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(started[b"third"].wait(), 0.1)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("width", [5000, 5001])
def test_pose_pixel_limit(width: int) -> None:
    content = BytesIO()
    Image.new("1", (width, 4000)).save(content, format="PNG")
    if width == 5000:
        validate_pose_image(content.getvalue())
    else:
        with pytest.raises(ValueError, match="20 megapixels"):
            validate_pose_image(content.getvalue())


def test_oversized_webp_is_rejected_before_opening_decoder() -> None:
    content = BytesIO()
    Image.new("RGB", (5001, 4000)).save(content, format="WEBP", lossless=True)
    with patch.object(Image, "open", wraps=Image.open) as open_image:
        with pytest.raises(ValueError, match="20 megapixels"):
            validate_pose_image(content.getvalue())
    open_image.assert_not_called()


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
    poses: ItpModule, filename: str, motion_name: str | None, expected: str
) -> None:
    await poses.create_from_bytes(
        filename, content=b64decode(_IMAGES["png"]), motion_name=motion_name
    )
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
            await client.itp.create_from_bytes("pose.png", content=b64decode(_IMAGES["png"]))
        assert failure.value.kind == "uncertain"
    finally:
        client.close()


@pytest.mark.parametrize("fault", ["timeout", "request_timeout", "gateway_timeout", "invalid_gzip"])
async def test_pose_unknown_outcome_allows_explicit_replay(fault: str) -> None:
    requests: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.content)
        if len(requests) == 1:
            if fault == "request_timeout":
                return httpx.Response(408, text="Request timeout")
            if fault == "gateway_timeout":
                return httpx.Response(504, text="Upstream response was lost")
            if fault == "invalid_gzip":
                return httpx.Response(
                    200,
                    headers={"Content-Encoding": "gzip"},
                    stream=httpx.ByteStream(b"invalid compressed response"),
                )
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(
            200, json={"data": {"create_image_to_pose": {"job": {"id": "job1", "status": "READY"}}}}
        )

    client = Uthana("test-key", telemetry=False, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(UthanaError, match="not confirmed") as failure:
            await client.itp.create_from_bytes(
                "pose.png", content=b64decode(_IMAGES["png"]), request_id="pose-01"
            )
        assert failure.value.kind == "uncertain"
        assert failure.value.status_code == {"gateway_timeout": 504, "request_timeout": 408}.get(
            fault, 502
        )
        assert len(requests) == 1
        job = await client.itp.create_from_bytes(
            "pose.png", content=b64decode(_IMAGES["png"]), request_id="pose-01"
        )
        assert job == {"id": "job1", "status": "READY"}
        assert all(b'"request_id": "pose-01"' in request for request in requests)
    finally:
        client.close()


@pytest.mark.parametrize(
    "error_type", [httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError]
)
async def test_pose_connection_failure_is_preserved(error_type: type[httpx.TransportError]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error_type("no connection available", request=request)

    client = Uthana("test-key", telemetry=False, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(error_type, match="no connection available"):
            await client.itp.create_from_bytes("pose.png", content=b64decode(_IMAGES["png"]))
    finally:
        client.close()


@pytest.mark.parametrize(
    ("path", "error_type", "data", "kind"),
    [
        (..., None, None, "graphql"),
        (None, None, None, "uncertain"),
        (["unexpected_field"], None, None, "uncertain"),
        (None, None, {"create_image_to_pose": None}, "uncertain"),
        (["create_image_to_pose"], "PoseImageError", {"create_image_to_pose": None}, "graphql"),
        (
            ["create_image_to_pose"],
            "PoseImageError",
            {"create_image_to_pose": {"job": {"id": "job1", "status": "READY"}}},
            "uncertain",
        ),
        (["create_image_to_pose"], None, {"create_image_to_pose": None}, "uncertain"),
        (
            ["create_image_to_pose", "job", "status"],
            None,
            {"create_image_to_pose": None},
            "uncertain",
        ),
    ],
)
async def test_pose_graphql_execution_errors(
    path: object, error_type: str | None, data: dict[str, object] | None, kind: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        error: dict[str, object] = {"message": "Pose error", "type": error_type}
        if path is not ...:
            error["path"] = path
        body: dict[str, object] = {"errors": [error]}
        if data is not None:
            body["data"] = data
        return httpx.Response(200, json=body)

    client = Uthana("test-key", telemetry=False, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(UthanaError) as failure:
            await client.itp.create_from_bytes("pose.png", content=b64decode(_IMAGES["png"]))
        assert failure.value.kind == kind
    finally:
        client.close()
