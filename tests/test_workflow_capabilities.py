# (c) Copyright 2026 Uthana, Inc. All Rights Reserved

"""Public SDK workflows exercise shared HTTP transport with synthetic responses."""

import json
from base64 import b64decode
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import Awaitable, Callable, Literal, cast
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from uthana import Uthana
from uthana.graphql import q
from uthana.types import CharacterPreviewResult, Error, UthanaError, VtmModelType

pytestmark = pytest.mark.usefixtures("without_upload_policy")


def client_for(handler) -> Uthana:
    return Uthana(
        "synthetic-key",
        domain="staging.uthana.com",
        telemetry=False,
        transport=httpx.MockTransport(handler),
        trust_env=False,
    )


def multipart(request: httpx.Request) -> tuple[dict, dict, bytes, str]:
    body = request.read()
    message = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n" + body
    )
    parts = {p.get_param("name", header="content-disposition"): p for p in message.iter_parts()}
    operation_bytes = parts["operations"].get_payload(decode=True)
    mapping_bytes = parts["map"].get_payload(decode=True)
    content = parts["0"].get_payload(decode=True)
    filename = parts["0"].get_filename()
    assert isinstance(operation_bytes, bytes)
    assert isinstance(mapping_bytes, bytes)
    assert isinstance(content, bytes)
    assert isinstance(filename, str)
    return json.loads(operation_bytes), json.loads(mapping_bytes), content, filename


def test_edit_returns_job() -> None:
    job = {"id": "j1", "status": "READY"}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "create_motion_edit_job(" in body["query"]
        assert body["variables"] == {
            "motion_id": "m1",
            "prompt": "Wave higher",
            "character_id": "c1",
        }
        return httpx.Response(200, json={"data": {"create_motion_edit_job": {"job": job}}})

    client = client_for(handler)
    assert client.motions.create_edit_job_sync("m1", " Wave higher ", character_id="c1") == job


@pytest.mark.asyncio
async def test_edit_rejects_invalid_prompt_and_handles_unconfirmed_job() -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"data": {"create_motion_edit_job": {"job": {}}}})

    client = client_for(handler)
    for prompt in [" ", "bad\x00", "a" * 2001]:
        with pytest.raises(ValueError):
            await client.motions.create_edit_job("m1", prompt)
    with pytest.raises(UthanaError) as error:
        await client.motions.create_edit_job("m1", "Wave higher")
    assert error.value.kind == "uncertain"
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_motion_metadata_catalog_and_trim_contracts() -> None:
    requests = []
    motion = {"id": "motion1", "name": "Walk", "assets": [{"uid": "bundle", "metadata": {}}]}
    catalog = {
        "org": {"id": "org1"},
        "motions": [
            {
                "id": "motion1",
                "tags": {
                    "Model": "video-to-motion-2.1",
                    "input_fps": 30.0,
                    "detected_human_ids": [1],
                    "preserve_video_fps": False,
                },
            }
        ],
    }

    def handler(request):
        document = json.loads(request.content)
        requests.append(document)
        if document["query"] == q.GET_MOTION:
            return httpx.Response(200, json={"data": {"motion": motion}})
        if document["query"] == q.MOTION_CATALOG:
            return httpx.Response(200, json={"data": catalog})
        return httpx.Response(
            200, json={"data": {"trim_and_loop_motion": {"motion": {"id": "trim1"}}}}
        )

    client = client_for(handler)
    assert await client.motions.get("motion1") == motion
    assert await client.motions.catalog() == catalog
    assert await client.motions.trim("motion1", 0.25, 0.75, "Edited walk") == {"id": "trim1"}
    assert requests[0]["variables"] == {"motion_id": "motion1"}
    assert requests[2]["variables"] == {
        "motion_id": "motion1",
        "start": 0.25,
        "end": 0.75,
        "name": "Edited walk",
    }
    assert "loop: false" in requests[2]["query"]
    assert 'app_ids: ["motion_viewer"]' in requests[1]["query"]
    client.close()


@pytest.mark.asyncio
async def test_catalog_does_not_change_existing_simple_list() -> None:
    client = client_for(lambda _: httpx.Response(200, json={"data": {"motions": []}}))
    assert await client.motions.list() == []
    client.close()


@pytest.mark.asyncio
async def test_export_options_and_preview_endpoint() -> None:
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=b"asset")

    client = client_for(handler)
    assert (
        await client.motions.download(
            "char1",
            "motion1",
            output_format="bvh",
            fps=30,
            no_mesh=False,
            in_place=True,
            roblox_compatible=True,
            speed_multiplier=1.25,
            torso_only=True,
            max_bytes=10,
        )
        == b"asset"
    )
    params = dict(requests[0].url.params)
    assert params == {
        "fps": "30",
        "no_mesh": "false",
        "in_place": "true",
        "roblox_compatible": "true",
        "speed_multiplier": "1.25",
        "torso_only": "true",
    }
    assert requests[0].url.path.endswith("/bvh/char1-motion1.bvh")
    assert await client.motions.preview("char1", "motion1", format="apng", max_bytes=10) == b"asset"
    assert requests[1].url.path == "/app/preview/char1/motion1/preview.png"
    assert not requests[1].url.query
    assert await client.motions.preview("char1", "motion1") == b"asset"
    assert requests[2].url.path.endswith("preview.webm")
    assert requests[2].extensions["timeout"]["read"] == 60.0
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["preview", "download"])
async def test_asset_methods_enforce_size_bound(method: str) -> None:
    client = client_for(lambda _: httpx.Response(200, content=b"oversized"))
    with pytest.raises(UthanaError) as error:
        await getattr(client.motions, method)("char1", "motion1", max_bytes=3)
    assert error.value.kind == "response_too_large"
    client.close()


@pytest.mark.asyncio
async def test_robot_download_uses_csv_route_and_long_timeout() -> None:
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=b"Frame,root_x\n0,0.0\n")

    client = client_for(handler)
    data = await client.motions.download_robot("char1", "motion1", fps=60, max_bytes=100)
    assert data == b"Frame,root_x\n0,0.0\n"
    assert requests[0].method == "GET"
    assert requests[0].url.path == (
        "/motion/file/motion_viewer/char1/motion1/csv/unitree_g1_char1-motion1.csv"
    )
    assert dict(requests[0].url.params) == {"fps": "60"}
    assert requests[0].extensions["timeout"]["read"] == 660.0
    assert requests[0].extensions["timeout"]["connect"] == 15.0
    await client.motions.download_robot("char1", "motion1")
    assert not requests[1].url.query
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"robot": "spot"}, "Robot must be unitree_g1"),
        ({"fps": 25}, "24, 30, or 60"),
        ({"fps": True}, "24, 30, or 60"),
        ({"fps": "30"}, "24, 30, or 60"),
    ],
)
async def test_robot_download_rejects_invalid_options_before_network(kwargs, message) -> None:
    client = client_for(lambda _: pytest.fail("Unexpected HTTP request"))
    with pytest.raises(ValueError, match=message):
        await client.motions.download_robot("char1", "motion1", **kwargs)
    client.close()


def test_robot_download_sync_and_size_bound() -> None:
    client = client_for(lambda _: httpx.Response(200, content=b"oversized"))
    with pytest.raises(UthanaError) as error:
        client.motions.download_robot_sync("char1", "motion1", max_bytes=3)
    assert error.value.kind == "response_too_large"
    assert client.motions.download_robot_sync("char1", "motion1", fps=24) == b"oversized"
    client.close()


@pytest.mark.asyncio
async def test_preview_invalid_format_never_requests_network() -> None:
    client = client_for(lambda _: pytest.fail("Unexpected HTTP request"))
    with pytest.raises(ValueError, match="Preview format"):
        await client.motions.preview(
            "char1", "motion1", format=cast(Literal["webm", "apng"], "gif")
        )
    client.close()


@pytest.mark.asyncio
async def test_bake_includes_source_only_when_provided() -> None:
    variables = []

    def handler(request):
        payload = json.loads(request.content)
        variables.append(payload["variables"])
        assert "motion_id: $sourceMotionId" in payload["query"]
        return httpx.Response(
            200, json={"data": {"create_motion_from_gltf": {"motion": {"id": "saved"}}}}
        )

    client = client_for(handler)
    result = await client.motions.bake_with_changes(
        '{"asset":{"version":"2.0"}}', "Save", character_id="char1", source_motion_id="motion1"
    )
    assert result.motion_id == "saved"
    assert result.character_id == "char1"
    assert variables[0]["sourceMotionId"] == "motion1"
    await client.motions.bake_with_changes("{}", "Old caller")
    assert "sourceMotionId" not in variables[1]
    client.close()


@pytest.mark.asyncio
async def test_character_snapshot_warning_name_and_timeout() -> None:
    captured = []

    def handler(request):
        captured.append((request, multipart(request)))
        return httpx.Response(
            200,
            json={
                "data": {
                    "create_character": {
                        "character": {"id": "char1", "name": "Uploaded"},
                        "auto_rig_confidence": 0.75,
                        "message": "FBX compatibility warning",
                    }
                }
            },
        )

    client = client_for(handler)
    content = b"Kaydara FBX Binary  snapshot"
    result = await client.characters.create_from_bytes(
        "character.fbx",
        content,
        name="  Armure é  ",
        auto_rig=False,
        front_facing=True,
        rerig_target="humanoid",
        include_fingers=True,
    )
    request, (operation, mapping, actual_content, filename) = captured[0]
    assert actual_content == content
    assert filename == "character.fbx"
    assert mapping == {"0": ["variables.file"]}
    assert operation["variables"] == {
        "name": "  Armure é  ",
        "file": None,
        "auto_rig": False,
        "auto_rig_front_facing": True,
        "rerig_target": "humanoid",
        "include_fingers": True,
    }
    assert "message" in operation["query"]
    assert request.extensions["timeout"]["read"] == 360
    assert request.extensions["timeout"]["connect"] == 15
    assert result.character_id == "char1"
    assert result.message == "FBX compatibility warning"
    assert result.auto_rig_confidence == 0.75
    assert result.url.endswith("/char1/character.fbx")
    client.close()


@pytest.mark.asyncio
async def test_character_file_reuses_snapshot_and_detected_format(tmp_path: Path) -> None:
    source = tmp_path / "mesh.data"
    snapshot = b"glTF" + b"0" * 30
    source.write_bytes(snapshot)
    client = client_for(lambda _: pytest.fail("Unexpected HTTP request"))
    upload = AsyncMock(return_value="result")
    with patch.object(client.characters, "create_from_bytes", upload):
        assert await client.characters.create_from_file(str(source), max_bytes=100) == "result"
    assert upload.await_args is not None
    assert upload.await_args.args == ("mesh.glb", snapshot)
    assert upload.await_args.kwargs["name"] == "mesh"
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("max_bytes", [0, -1, True, 1.5])
async def test_upload_invalid_bound_before_read_or_network(max_bytes) -> None:
    client = client_for(lambda _: pytest.fail("Unexpected HTTP request"))
    calls: list[tuple[Callable[..., Awaitable[object]], tuple]] = [
        (client.characters.create_from_bytes, ("char.glb", b"123")),
        (client.characters.create_from_file, ("missing.glb",)),
        (client.vtm.create_from_bytes, ("clip.mp4", b"123")),
        (client.vtm.create, ("missing.mp4",)),
    ]
    for method, args in calls:
        with pytest.raises(ValueError, match="positive integer"):
            await method(*args, max_bytes=max_bytes)
    client.close()


@pytest.mark.asyncio
async def test_upload_bytes_limits_before_network() -> None:
    client = client_for(lambda _: pytest.fail("Unexpected HTTP request"))
    calls: list[tuple[Callable[..., Awaitable[object]], str]] = [
        (client.characters.create_from_bytes, "char.glb"),
        (client.vtm.create_from_bytes, "clip.mp4"),
    ]
    for method, filename in calls:
        with pytest.raises(ValueError, match="exceeds"):
            await method(filename, b"1234", max_bytes=3)
        with pytest.raises(ValueError, match="nonempty bytes"):
            await method(filename, b"")
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,expected_model",
    [("video-to-motion-v2", "video-to-motion-2.0"), ("video-to-motion-3.0", "video-to-motion-3.0")],
)
async def test_video_snapshot_alias_and_explicit_name(
    *, model: VtmModelType, expected_model: str
) -> None:
    captured = []

    def handler(request):
        captured.append(multipart(request))
        return httpx.Response(
            200,
            json={
                "data": {
                    "create_video_to_motion": {
                        "job": {"id": "job1", "status": "PENDING", "model": expected_model}
                    }
                }
            },
        )

    client = client_for(handler)
    result = await client.vtm.create_from_bytes(
        "clip.mp4", b"snapshot", motion_name="  Name é  ", model=model
    )
    operation, mapping, content, filename = captured[0]
    assert operation["variables"] == {
        "file": None,
        "motion_name": "  Name é  ",
        "model": expected_model,
    }
    assert mapping == {"0": ["variables.file"]}
    assert filename == "clip.mp4"
    assert content == b"snapshot"
    assert result == {"id": "job1", "status": "PENDING", "model": expected_model}
    client.close()


@pytest.mark.asyncio
async def test_video_trim_uses_multipart_and_preserves_limit_error(tmp_path: Path) -> None:
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"source")
    trim = {"start_seconds": 2, "duration_seconds": 70}
    details = {
        "duration_seconds": 70,
        "processing_fps": 30,
        "max_frames": 1902,
        "max_seconds": 63.4,
    }

    def handler(request):
        operation, mapping, content, _filename = multipart(request)
        assert "trim: $trim" in operation["query"]
        assert operation["variables"]["trim"] == trim
        assert mapping == {"0": ["variables.file"]}
        assert content == b"source"
        return httpx.Response(
            200,
            json={"errors": [{"message": "Trim the video to 63.4 seconds", "details": details}]},
        )

    client = client_for(handler)
    try:
        with pytest.raises(UthanaError, match="63.4 seconds") as error:
            await client.vtm.create(str(clip), trim=trim)
        assert error.value.response_data["errors"][0]["details"] == details
        with pytest.raises(UthanaError, match="63.4 seconds"):
            await client.vtm.create(str(clip), trim=trim, max_bytes=100)
    finally:
        client.close()


@pytest.mark.asyncio
async def test_video_file_reuses_snapshot(tmp_path: Path) -> None:
    source = tmp_path / "video.mov"
    source.write_bytes(b"snapshot")
    client = client_for(lambda _: pytest.fail("Unexpected HTTP request"))
    upload = AsyncMock(return_value={"id": "job1"})
    with patch.object(client.vtm, "create_from_bytes", upload):
        assert await client.vtm.create(str(source), max_bytes=100) == {"id": "job1"}
    assert upload.await_args is not None
    assert upload.await_args.args == ("video.mov", b"snapshot")
    assert upload.await_args.kwargs["motion_name"] == "video"
    client.close()


@pytest.mark.asyncio
async def test_usage_prices_and_download_allowed_are_read_queries() -> None:
    captured = []
    prices = [{"model_key": "model", "billing_unit": "second", "unit_price": 0.1}]
    usage = {"org": {"payg_total_usd": 5}, "subscription": None, "payg_prices": prices}

    def handler(request):
        payload = json.loads(request.content)
        captured.append(payload)
        data: dict
        if payload["query"] == q.GET_USAGE:
            data = usage
        elif payload["query"] == q.GET_PRICES:
            data = {"payg_prices": prices}
        else:
            data = {"motion_download_allowed": {"allowed": False, "reason": "quota"}}
        return httpx.Response(200, json={"data": data})

    client = client_for(handler)
    assert await client.org.get_usage() == usage
    assert await client.org.get_prices() == prices
    assert await client.motions.download_allowed("motion1", "char1") == {
        "allowed": False,
        "reason": "quota",
    }
    assert captured[2]["variables"] == {"motion_id": "motion1", "character_id": "char1"}
    assert all(payload["query"].lstrip().startswith("query") for payload in captured)
    client.close()


@pytest.mark.asyncio
async def test_character_metadata_route_and_response() -> None:
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"bones": ["root"]})

    client = client_for(handler)
    assert await client.characters.metadata("char1") == {"bones": ["root"]}
    assert requests[0].url.path == "/motion/metadata/char1"
    assert requests[0].method == "GET"
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"null", b"[]", b"bad json", b"\xff"])
async def test_character_metadata_rejects_invalid_json(body: bytes) -> None:
    client = client_for(lambda _: httpx.Response(200, content=body))
    with pytest.raises(UthanaError, match="Invalid character metadata"):
        await client.characters.metadata("char1")
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "start,end",
    [
        (-0.1, 1),
        (0, 1.1),
        (0.5, 0.5),
        (0.9, 0.1),
        (float("nan"), 1),
        (0, float("inf")),
        (True, 1),
        (0, False),
    ],
)
async def test_trim_rejects_invalid_fractions_before_network(start: float, end: float) -> None:
    client = client_for(lambda _: pytest.fail("Unexpected HTTP request"))
    with pytest.raises(ValueError, match="Trim fractions"):
        await client.motions.trim("motion1", start, end, "Trim")
    client.close()


@pytest.mark.asyncio
async def test_image_upload_and_finalization_use_configured_transport(tmp_path: Path) -> None:
    source = tmp_path / "reference.png"
    snapshot = b"\x89PNG\r\n\x1a\nreference"
    source.write_bytes(snapshot)
    requests = []

    def handler(request):
        requests.append(request)
        data: dict
        if len(requests) == 1:
            operation, _, content, filename = multipart(request)
            assert operation["query"] == q.CREATE_IMAGE_FROM_IMAGE
            assert content == snapshot
            assert filename == "reference.png"
            data = {
                "create_image_from_image": {"character_id": "char1", "image": {"key": "image1"}}
            }
        else:
            operation = json.loads(request.content)
            assert operation["variables"]["name"] == "Character"
            data = {
                "create_character_from_image": {
                    "character": {"id": "char1"},
                    "auto_rig_confidence": 0.9,
                }
            }
        return httpx.Response(200, json={"data": data})

    client = client_for(handler)
    result = await client.characters.create_from_image(str(source), name="Character")
    assert result.character == {"id": "char1"}
    assert len(requests) == 2
    client.close()


@pytest.mark.asyncio
async def test_character_download_uses_shared_bounded_transport() -> None:
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, content=b"character-data")

    client = client_for(handler)
    with pytest.raises(UthanaError) as error:
        await client.characters.download("char1", max_bytes=3)
    assert error.value.kind == "response_too_large"
    assert requests[0].url.path == "/motion/bundle/char1/character.glb"
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["character", "image"])
async def test_legacy_file_upload_keeps_open_stream_without_default_cap(
    tmp_path: Path, kind: str
) -> None:
    """A sparse input over128MiB reaches multipart without being buffered or rejected."""
    suffix = {"character": ".glb", "image": ".png"}[kind]
    source = tmp_path / ("source" + suffix)
    with source.open("wb") as output:
        output.write(b"glTF" if kind == "character" else b"test")
        output.truncate(128 * 1024 * 1024 + 1)
    observed = []

    async def graphql(query, variables=None, **kwargs):
        if "upload" in kwargs:
            filename, stream = kwargs["upload"]
            assert filename == "source" + suffix
            assert not isinstance(stream, bytes)
            assert stream.name == str(source)
            assert not stream.closed
            assert stream.tell() == 0
            if kind == "character":
                assert kwargs["timeout"] is None
            observed.append(stream)
        if kind == "character":
            return {"create_character": {"character": {"id": "char1"}}}
        if query == q.CREATE_IMAGE_FROM_IMAGE:
            return {"character_id": "char1", "image": {"key": "image1"}}
        return {"character": {"id": "char1"}}

    client = client_for(lambda _: pytest.fail("Unexpected HTTP request"))
    with patch.object(client, "_graphql", side_effect=graphql):
        if kind == "character":
            await client.characters.create_from_file(str(source))
        else:
            await client.characters.create_from_image(str(source))
    assert len(observed) == 1
    assert observed[0].closed
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("max_bytes", [None, 100])
@pytest.mark.parametrize("override", [None, 75.0])
async def test_character_file_timeout_depends_on_stream_or_snapshot(
    tmp_path: Path, max_bytes: int | None, override: float | None
) -> None:
    source = tmp_path / "character.glb"
    source.write_bytes(b"glTF" + b"0" * 30)
    observed = []

    def handler(request):
        observed.append(request.extensions["timeout"])
        return httpx.Response(
            200, json={"data": {"create_character": {"character": {"id": "char1"}}}}
        )

    client = Uthana(
        "synthetic-key",
        timeout=93.0,
        telemetry=False,
        transport=httpx.MockTransport(handler),
        trust_env=False,
    )
    await client.characters.create_from_file(str(source), max_bytes=max_bytes, timeout=override)
    default = 93.0 if max_bytes is None else 360.0
    assert observed[0]["read"] == (default if override is None else override)
    assert observed[0]["connect"] == (
        override if override is not None else (93.0 if max_bytes is None else 15.0)
    )
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["character", "video", "image"])
async def test_legacy_file_upload_can_opt_into_bound(tmp_path: Path, kind: str) -> None:
    suffix = {"character": ".glb", "video": ".mp4", "image": ".png"}[kind]
    source = tmp_path / ("source" + suffix)
    source.write_bytes(b"glTF" + b"0" * 30)
    client = client_for(lambda _: pytest.fail("Unexpected HTTP request"))
    with pytest.raises(ValueError, match="max_bytes"):
        if kind == "character":
            await client.characters.create_from_file(str(source), max_bytes=3)
        elif kind == "video":
            await client.vtm.create(str(source), max_bytes=3)
        else:
            await client.characters.create_from_image(str(source), max_bytes=3)
    client.close()


@pytest.mark.parametrize("payload", [{"motion": None}, {}, {"motion": {}}])
async def test_missing_motion_raises_not_found(payload):
    client = client_for(lambda _: httpx.Response(200, json={"data": payload}))
    try:
        with pytest.raises(UthanaError, match="Motion not found") as error:
            await client.motions.get("missing")
        assert error.value.status_code == 404
    finally:
        client.close()


@pytest.mark.parametrize("from_bytes", [True, False])
@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"character_id": "c1", "image": None},
        {"image": {"key": "image1"}},
        {"character_id": " ", "image": {"key": "k1"}},
        {"character_id": "c1", "image": {"key": " "}},
        {"character_id": 1, "image": {"key": "k1"}},
        {"character_id": "c1", "image": ["k1"]},
    ],
)
async def test_image_upload_missing_receipt_never_starts_generation(
    tmp_path: Path, payload: object, from_bytes: bool
) -> None:
    source = tmp_path / "reference.png"
    source.write_bytes(b"image")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"data": {"create_image_from_image": payload}})

    client = client_for(handler)
    try:
        with pytest.raises(UthanaError) as error:
            if from_bytes:
                await client.characters.prepare_from_image_bytes(source.name, source.read_bytes())
            else:
                await client.characters.create_from_image(str(source))
        assert error.value.kind == "uncertain"
        assert len(calls) == 1
    finally:
        client.close()


@pytest.mark.parametrize("filename", ["video.webm", "video.WEBM"])
async def test_webm_upload_rejected_before_network(tmp_path, filename):
    source = tmp_path / filename
    source.write_bytes(b"video")
    client = client_for(lambda _: pytest.fail("Unsupported video must not reach the API"))
    try:
        with pytest.raises(Error, match="Unsupported"):
            await client.vtm.create_from_bytes(filename, b"video")
        with pytest.raises(Error, match="Unsupported"):
            await client.vtm.create(str(source))
    finally:
        client.close()


@pytest.mark.asyncio
async def test_pose_upload_snapshot(tmp_path: Path) -> None:
    fixtures = Path(__file__).with_name("fixtures") / "pose-images.json"
    image = b64decode(json.loads(fixtures.read_text())["webp"])

    def handler(request: httpx.Request) -> httpx.Response:
        operation, mapping, content, filename = multipart(request)
        assert operation["variables"] == {
            "file": None,
            "motion_name": "pose",
            "character_id": "cTarget",
            "request_id": "sample",
        }
        assert mapping == {"0": ["variables.file"]}
        assert (filename, content) == ("pose.webp", image)
        return httpx.Response(200, json={"data": {"create_image_to_pose": {"job": {"id": "job1"}}}})

    client = client_for(handler)
    path = tmp_path / "pose.webp"
    path.write_bytes(image)
    assert await client.itp.create(path, character_id="cTarget", request_id="sample") == {
        "id": "job1"
    }
    client.close()


@pytest.mark.parametrize(
    "field", ["create_motion_edit_job", "mirror_motion", "create_text_to_motion"]
)
@pytest.mark.parametrize(
    "failure", ["read", "gateway", "malformed", "execution", "validation", "denied", "connect"]
)
async def test_paid_submission_outcomes(field: str, failure: str) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert field in json.loads(request.content)["query"]
        if failure == "read":
            raise httpx.ReadTimeout("lost", request=request)
        if failure == "connect":
            raise httpx.ConnectTimeout("not sent", request=request)
        if failure == "malformed":
            return httpx.Response(200, content=b"not-json")
        if failure == "gateway":
            return httpx.Response(502)
        if failure == "denied":
            return httpx.Response(
                200,
                json={
                    "data": None,
                    "errors": [
                        {"message": "denied", "type": "UserAccessRequired", "path": [field]}
                    ],
                },
            )
        if failure == "validation":
            return httpx.Response(200, json={"errors": [{"message": "invalid variable"}]})
        result = "job" if field == "create_motion_edit_job" else "motion"
        return httpx.Response(
            200, json={"data": None, "errors": [{"message": "lost", "path": [field, result, "id"]}]}
        )

    client = client_for(handler)
    try:
        with pytest.raises(httpx.ConnectTimeout if failure == "connect" else UthanaError) as exc:
            if field == "mirror_motion":
                await client.motions.mirror("m1")
            elif field == "create_motion_edit_job":
                await client.motions.create_edit_job("m1", "wave")
            else:
                await client.ttm.copy_from_library("wave")
        if failure != "connect":
            assert exc.value.kind == (
                "graphql" if failure in ("validation", "denied") else "uncertain"
            )
        assert calls == 1
    finally:
        client.close()


@pytest.mark.parametrize("bound", [None, 100])
@pytest.mark.parametrize("strip", [None, True, False])
@pytest.mark.parametrize("floor", [None, True, False])
async def test_character_rig_options(
    tmp_path: Path, bound: int | None, strip: bool | None, floor: bool | None
) -> None:
    path = tmp_path / "mesh.glb"
    path.write_bytes(b"glTF" + b"0" * 30)

    def handler(request: httpx.Request) -> httpx.Response:
        operation = multipart(request)[0]
        for key, expected in (
            ("auto_rig_strip_namespace", strip),
            ("auto_rig_feet_on_floor", floor),
        ):
            if expected is None:
                assert key not in operation["variables"]
                assert key not in operation["query"]
                continue
            assert f"${key}: Boolean" in operation["query"]
            assert operation["variables"][key] is expected
            assert f"{key}: ${key}" in operation["query"]
        return httpx.Response(
            200, json={"data": {"create_character": {"character": {"id": "c1", "name": "mesh"}}}}
        )

    client = client_for(handler)
    try:
        await client.characters.create_from_file(
            str(path),
            max_bytes=bound,
            auto_rig_strip_namespace=strip,
            auto_rig_feet_on_floor=floor,
        )
    finally:
        client.close()


@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize(
    "errors",
    [
        "upstream failure",
        [None],
        [{}],
        [{"message": " "}],
        [{"message": "lost", "path": ["create_motion_edit_job", "job", "id"]}],
    ],
)
async def test_invalid_paid_error_response_is_uncertain(status: int, errors: object) -> None:
    client = client_for(lambda request: httpx.Response(status, json={"errors": errors}))
    try:
        with pytest.raises(UthanaError) as exc:
            await client.motions.create_edit_job("m1", "wave")
        assert exc.value.kind == "uncertain"
    finally:
        client.close()


@pytest.mark.parametrize("status", [None, " ", 1])
async def test_missing_edit_status_preserves_job_id(status: object) -> None:
    job = {"id": "j1", "status": status}
    client = client_for(
        lambda request: httpx.Response(200, json={"data": {"create_motion_edit_job": {"job": job}}})
    )
    try:
        with pytest.raises(UthanaError) as exc:
            await client.motions.create_edit_job("m1", "wave")
        assert exc.value.kind == "uncertain"
        assert exc.value.response_data == {"job_id": "j1"}
    finally:
        client.close()


@pytest.mark.parametrize(
    "field", ["create_motion_edit_job", "create_text_to_motion_job", "create_video_to_motion"]
)
@pytest.mark.parametrize("job_id", ["j1", None, " ", 7])
async def test_recovery_uses_only_the_returned_job(field: str, job_id: object) -> None:
    envelope = {
        "job_id": "unrelated",
        "data": {field: {"job": {"id": job_id}}},
        "errors": [{"message": "failed", "path": [field, "job", "status"]}],
    }
    client = client_for(lambda request: httpx.Response(200, json=envelope))
    try:
        with pytest.raises(UthanaError) as exc:
            if field == "create_motion_edit_job":
                await client.motions.create_edit_job("m1", "wave")
            elif field == "create_video_to_motion":
                await client.vtm.create_from_bytes("clip.mp4", b"video")
            else:
                await client.ttm.create_job("wave", model="text-to-motion-3.0")
        assert exc.value.kind == "uncertain"
        result = exc.value.response_data
        assert result["data"] == envelope["data"] and result["errors"] == envelope["errors"]
        assert result.get("job_id") == ("j1" if job_id == "j1" else None)
    finally:
        client.close()


def test_library_search_sync_honors_async_override() -> None:
    client = client_for(lambda request: pytest.fail("Unexpected billable submission"))
    with patch.object(client.ttm, "library_search", new_callable=AsyncMock) as search:
        assert client.ttm.library_search_sync("wave", character_id="cAva") is search.return_value
        search.assert_awaited_once_with("wave", character_id="cAva")


@pytest.mark.parametrize("errors", [False, None, {}, [], "", 0])
async def test_invalid_errors_with_edit_receipt_still_require_recovery(errors: object) -> None:
    job = {"id": "j1", "status": "QUEUED"}
    envelope = {"data": {"create_motion_edit_job": {"job": job}}, "errors": errors}
    client = client_for(lambda request: httpx.Response(200, json=envelope))
    try:
        with pytest.raises(UthanaError) as exc:
            await client.motions.create_edit_job("m1", "wave")
        assert exc.value.kind == "uncertain"
        assert exc.value.response_data["job_id"] == "j1"
    finally:
        client.close()


async def test_update_accepts_receipt_with_empty_errors() -> None:
    motion = {"id": "m1", "name": "Wave"}
    envelope = {"data": {"update_motion": {"motion": motion}}, "errors": []}
    client = client_for(lambda request: httpx.Response(200, json=envelope))
    try:
        assert await client.motions.rename("m1", "Wave") == motion
    finally:
        client.close()


@pytest.mark.parametrize("data", [[], False, "invalid", {}, {"other": None}])
async def test_malformed_data_prevents_confirmed_edit_rejection(data: object) -> None:
    error = {
        "message": "Balance",
        "type": "InsufficientBalance",
        "path": ["create_motion_edit_job"],
    }
    envelope = {"data": data, "errors": [error]}
    client = client_for(lambda request: httpx.Response(200, json=envelope))
    try:
        with pytest.raises(UthanaError) as exc:
            await client.motions.create_edit_job("m1", "wave")
        assert exc.value.kind == "uncertain"
    finally:
        client.close()


@pytest.mark.parametrize("field", ["mirror_motion", "create_motion_edit_job"])
@pytest.mark.parametrize("shape", ["absent", "root_null", "field_null"])
async def test_paid_execution_rejection_requires_explicit_null(field: str, shape: str) -> None:
    error = {"message": "Balance", "type": "InsufficientBalance", "path": [field]}
    envelope: dict = {"errors": [error]}
    if shape != "absent":
        envelope["data"] = None if shape == "root_null" else {field: None}
    client = client_for(lambda request: httpx.Response(200, json=envelope))
    try:
        with pytest.raises(UthanaError) as exc:
            if field == "mirror_motion":
                await client.motions.mirror("m1")
            else:
                await client.motions.create_edit_job("m1", "wave")
        assert exc.value.kind == ("uncertain" if shape == "absent" else "graphql")
    finally:
        client.close()


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        ({"data": None}, "uncertain"),
        ({"data": {"create_motion_edit_job": None}}, "uncertain"),
        ({"message": "Bad request"}, "http"),
    ],
)
async def test_http_rejection_without_graphql_errors(body: dict, kind: str) -> None:
    client = client_for(lambda request: httpx.Response(400, json=body))
    try:
        with pytest.raises(UthanaError) as exc:
            await client.motions.create_edit_job("m1", "wave")
        assert exc.value.kind == kind
        assert exc.value.status_code == 400
    finally:
        client.close()


async def test_edit_request_timeout_is_uncertain() -> None:
    client = client_for(lambda request: httpx.Response(408, text="Request timeout"))
    try:
        with pytest.raises(UthanaError) as exc:
            await client.motions.create_edit_job("m1", "wave")
        assert exc.value.kind == "uncertain"
        assert exc.value.status_code == 408
    finally:
        client.close()


@pytest.mark.parametrize("status", [307, 408, 499, 504])
@pytest.mark.parametrize(
    "operation", ["edit", "text", "text_job", "video", "mesh", "image", "prompt"]
)
async def test_lost_submission_receipt(operation: str, status: int) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, text="Gateway response", headers={"Location": "/again"})

    client = client_for(handler)
    try:
        with pytest.raises(UthanaError) as exc:
            if operation == "edit":
                await client.motions.create_edit_job("m1", "wave")
            elif operation == "text":
                await client.ttm.create("wave", model="vqvae-v1")
            elif operation == "text_job":
                await client.ttm.create_job("wave", model="text-to-motion-3.0")
            elif operation == "video":
                await client.vtm.create_from_bytes("clip.mp4", b"video")
            elif operation == "prompt":
                await client.characters.create_from_prompt(prompt="a pilot")
            elif operation == "mesh":
                await client.characters.create_from_bytes("mesh.glb", b"glTF")
            else:
                await client.characters.prepare_from_image_bytes("pose.png", b"image")
        assert exc.value.kind == "uncertain"
        assert exc.value.status_code == status
        assert calls == 1
    finally:
        client.close()


@pytest.mark.parametrize("motion", [None, {}, {"id": 42}, {"id": " "}])
def test_text_generation_requires_a_motion_id(motion: object) -> None:
    client = client_for(
        lambda request: httpx.Response(
            200, json={"data": {"create_text_to_motion": {"motion": motion}}}
        )
    )
    try:
        with pytest.raises(UthanaError) as exc:
            client.ttm.create_sync("wave", model="diffusion-v2")
        assert exc.value.kind == "uncertain"
    finally:
        client.close()


@pytest.mark.parametrize("field", ["create_text_to_motion_job", "create_video_to_motion"])
async def test_generation_requires_a_job_id(field: str) -> None:
    client = client_for(
        lambda request: httpx.Response(200, json={"data": {field: {"job": {"id": " "}}}})
    )
    try:
        with pytest.raises(UthanaError) as exc:
            if field == "create_video_to_motion":
                await client.vtm.create_from_bytes("clip.mp4", b"video")
            else:
                await client.ttm.create_job("wave", model="text-to-motion-3.0")
        assert exc.value.kind == "uncertain"
    finally:
        client.close()


@pytest.mark.parametrize("field", ["create_character", "create_character_from_image"])
async def test_character_submission_requires_an_id(field: str) -> None:
    client = client_for(
        lambda request: httpx.Response(200, json={"data": {field: {"character": {"id": " "}}}})
    )
    try:
        with pytest.raises(UthanaError) as exc:
            if field == "create_character":
                await client.characters.create_from_bytes("mesh.glb", b"glTF")
            else:
                preview = CharacterPreviewResult(character_id="c1", previews=[], prompt="")
                await client.characters.generate_from_image(preview, "image-key")
        assert exc.value.kind == "uncertain"
    finally:
        client.close()


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {"images": [{"key": "k1"}]},
        {"character_id": " ", "images": [{"key": "k1"}]},
        {"character_id": "c1", "images": []},
        {"character_id": "c1", "images": {"key": "k1"}},
        {"character_id": "c1", "images": [{"key": "k1"}, {"key": " "}]},
        {"character_id": "c1", "images": [None]},
    ],
)
@pytest.mark.parametrize("with_callback", [True, False])
def test_invalid_prompt_receipt_stops_before_selection(
    payload: object, with_callback: bool
) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"data": {"create_image_from_text": payload}})

    client = client_for(handler)
    picker = AsyncMock(return_value="k1")
    try:
        with pytest.raises(UthanaError) as exc:
            client.characters.create_from_prompt_sync(
                prompt="a pilot", on_previews_ready=picker if with_callback else None
            )
        assert exc.value.kind == "uncertain"
        picker.assert_not_called()
        assert len(calls) == 1
    finally:
        client.close()


@pytest.mark.parametrize("selection", [None, " ", "unknown", ["k1"]])
async def test_prompt_picker_must_select_a_returned_key(selection: object) -> None:
    payload = {"character_id": "c1", "images": [{"key": "k1"}]}
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"data": {"create_image_from_text": payload}})

    client = client_for(handler)
    try:
        with pytest.raises(UthanaError, match="Select an image key") as exc:
            await client.characters.create_from_prompt(
                prompt="a pilot", on_previews_ready=lambda images: selection
            )
        assert exc.value.status_code == 400
        assert len(calls) == 1
    finally:
        client.close()
