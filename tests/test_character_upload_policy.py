"""Character inputs use the current organization's advertised limits."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from uthana import Uthana, UthanaError
from uthana.modules import org


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["mesh-file", "mesh-bytes", "image-file", "image-bytes"])
async def test_character_policy_rejects_before_upload(operation: str, tmp_path: Path) -> None:
    category = "character_mesh" if operation.startswith("mesh") else "character_image"
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert json.loads(request.content)["query"] == "query { org { upload_limits } }"
        return httpx.Response(
            200, json={"data": {"org": {"upload_limits": [{"category": category, "max_bytes": 3}]}}}
        )

    client = Uthana(
        "synthetic", telemetry=False, trust_env=False, transport=httpx.MockTransport(handler)
    )
    source = tmp_path / ("character.glb" if category == "character_mesh" else "reference.png")
    source.write_bytes(b"abcd")
    with pytest.raises(ValueError, match=category.replace("_", " ")):
        if operation == "mesh-file":
            await client.characters.create_from_file(str(source))
        elif operation == "mesh-bytes":
            await client.characters.create_from_bytes(source.name, source.read_bytes())
        elif operation == "image-file":
            await client.characters.create_from_image(str(source))
        else:
            await client.characters.prepare_from_image_bytes(source.name, source.read_bytes())
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "timeout", "lookup_timeout"), [("unsupported", 1, 1), ("timeout", 60, 5)]
)
async def test_character_upload_can_reach_a_server_without_policy_metadata(
    failure: str, timeout: int, lookup_timeout: int
) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "application/json" in request.headers["content-type"]:
            if failure == "timeout":
                raise httpx.ReadTimeout("policy lookup timed out", request=request)
            return httpx.Response(
                200, json={"errors": [{"message": "Unknown field upload_limits"}]}
            )
        data = {"create_character": {"character": {"id": "ch1"}}}
        return httpx.Response(200, json={"data": data})

    client = Uthana(
        "synthetic", telemetry=False, trust_env=False, transport=httpx.MockTransport(handler)
    )
    result = await client.characters.create_from_bytes("character.glb", b"glTF", timeout=timeout)
    assert result.character_id == "ch1"
    assert [request.extensions["timeout"]["read"] for request in requests] == [
        lookup_timeout,
        timeout,
    ]


@pytest.mark.asyncio
async def test_public_policy_lookup_preserves_authentication_error() -> None:
    client = Uthana(
        "synthetic",
        telemetry=False,
        trust_env=False,
        transport=httpx.MockTransport(lambda _: httpx.Response(401, text="Invalid credentials")),
    )
    with pytest.raises(UthanaError, match="Invalid credentials"):
        await client.org.get_upload_limit("character_mesh")


@pytest.mark.asyncio
async def test_cancelling_as_policy_lookup_completes_does_not_submit_upload() -> None:
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert json.loads(request.content)["query"] == "query { org { upload_limits } }"
        upload.cancel()
        return httpx.Response(200, json={"data": {"org": {"upload_limits": []}}})

    client = Uthana(
        "synthetic", telemetry=False, trust_env=False, transport=httpx.MockTransport(handler)
    )
    upload = asyncio.create_task(client.characters.create_from_bytes("character.glb", b"glTF"))
    with pytest.raises(asyncio.CancelledError):
        await upload
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_policy_preserves_split_timeouts_without_using_read_as_total_deadline() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["query"] == "query { org { upload_limits } }"
        assert request.extensions["timeout"] == {
            "connect": 2,
            "read": 0.001,
            "write": 5,
            "pool": 5,
        }
        await asyncio.sleep(0.02)
        return httpx.Response(
            200,
            json={
                "data": {"org": {"upload_limits": [{"category": "character_mesh", "max_bytes": 3}]}}
            },
        )

    client = Uthana(
        "synthetic", telemetry=False, trust_env=False, transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ValueError, match="character mesh"):
        await client.characters.create_from_bytes(
            "character.glb", b"glTF", timeout=httpx.Timeout(None, connect=2, read=0.001)
        )


@pytest.mark.asyncio
async def test_policy_timeout_does_not_wait_for_transport_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finish_cleanup = asyncio.Event()
    did_exit = asyncio.Event()
    monkeypatch.setattr(org, "UPLOAD_POLICY_TIMEOUT_SECONDS", 0.01)

    async def handler(request: httpx.Request) -> httpx.Response:
        if "application/json" in request.headers["content-type"]:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await finish_cleanup.wait()
                did_exit.set()
                raise httpx.ReadError("Policy connection closed", request=request) from None
        data = {"create_character": {"character": {"id": "ch1"}}}
        return httpx.Response(200, json={"data": data})

    client = Uthana(
        "synthetic", telemetry=False, trust_env=False, transport=httpx.MockTransport(handler)
    )
    try:
        result = await asyncio.wait_for(
            client.characters.create_from_bytes("character.glb", b"glTF"), timeout=0.5
        )
        assert result.character_id == "ch1"
        assert not did_exit.is_set()
    finally:
        finish_cleanup.set()
        await asyncio.wait_for(did_exit.wait(), timeout=1)
