"""Character inputs use the current organization's advertised limits."""

import asyncio
import json
from pathlib import Path
from typing import Any, AsyncGenerator, AsyncIterator, Generator

import httpx
import pytest
from anyio import CancelScope

from uthana import Uthana, UthanaError
from uthana import client as client_module
from uthana.modules import org
from uthana.types import Error


def policy_client(*args: Any, transport: httpx.AsyncBaseTransport, **kwargs: Any) -> Uthana:
    client = Uthana(*args, **kwargs)
    # Provide the SDK-owned transport's offline stand-in after capability selection.
    client._transport = transport
    return client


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

    client = policy_client(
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
                200,
                json={"errors": [{"message": "Unknown field upload_limits"}]},
                headers={"Set-Cookie": "session=old; Path=/"},
            )
        assert "cookie" not in request.headers
        data = {"create_character": {"character": {"id": "ch1"}}}
        return httpx.Response(200, json={"data": data})

    client = policy_client(
        "synthetic", telemetry=False, trust_env=False, transport=httpx.MockTransport(handler)
    )
    result = await client.characters.create_from_bytes("character.glb", b"glTF", timeout=timeout)
    assert result.character_id == "ch1"
    assert [request.extensions["timeout"]["read"] for request in requests] == [
        lookup_timeout,
        timeout,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        "lookup",
        "upload",
        "upload-stalled-body",
        "upload-auth-stalled-body",
        "upload-auth-invalid-encoding",
    ],
)
async def test_authentication_failure_stops_before_upload(
    operation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(org, "UPLOAD_POLICY_TIMEOUT_SECONDS", 0.01)

    class AuthenticationResponse(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            if operation == "upload-auth-invalid-encoding":
                yield b"not a gzip stream"
            else:
                yield b" "
                await asyncio.Event().wait()

    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert "application/json" in request.headers["content-type"]
        if operation.endswith("stalled-body"):
            return httpx.Response(401, stream=AuthenticationResponse())
        if operation == "upload-auth-invalid-encoding":
            return httpx.Response(
                401, headers={"Content-Encoding": "gzip"}, stream=AuthenticationResponse()
            )
        return httpx.Response(401, text="Invalid credentials")

    class ResponseAuth(httpx.Auth):
        requires_response_body = True

    client = policy_client(
        access_token=ResponseAuth() if operation.startswith("upload-auth-") else "synthetic",
        telemetry=False,
        trust_env=False,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(UthanaError, match="Uthana API error 401"):
        if operation == "lookup":
            await client.org.get_upload_limit("character_mesh")
        else:
            await client.characters.create_from_bytes("character.glb", b"glTF")
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_cancelling_as_policy_lookup_completes_does_not_submit_upload() -> None:
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert json.loads(request.content)["query"] == "query { org { upload_limits } }"
        asyncio.get_running_loop().call_soon(upload.cancel)
        await asyncio.sleep(0)
        return httpx.Response(200, json={"data": {"org": {"upload_limits": []}}})

    client = policy_client(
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

    client = policy_client(
        "synthetic", telemetry=False, trust_env=False, transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ValueError, match="character mesh"):
        await client.characters.create_from_bytes(
            "character.glb", b"glTF", timeout=httpx.Timeout(None, connect=2, read=0.001)
        )


@pytest.mark.parametrize("trickle", [True, False])
@pytest.mark.parametrize("custom_auth", [True, False])
def test_sync_upload_survives_policy_deadline_without_closing_shared_transport(
    monkeypatch: pytest.MonkeyPatch,
    trickle: bool,
    custom_auth: bool,
) -> None:
    monkeypatch.setattr(org, "UPLOAD_POLICY_TIMEOUT_SECONDS", 0.02)

    class PolicyResponse(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            if not trickle:
                yield b'{"data":{"org":{"upload_limits":[]}}}'
                return
            while True:
                yield b" "
                await asyncio.sleep(0.001)

        async def aclose(self) -> None:
            await asyncio.sleep(0.05)
            self.closed = True

    class UploadTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.closed = False
            self.stream = PolicyResponse()

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert not self.closed
            if "application/json" in request.headers["content-type"]:
                assert request.extensions["timeout"]["read"] == 0.02
                return httpx.Response(200, stream=self.stream)
            assert self.stream.closed
            return httpx.Response(
                200, json={"data": {"create_character": {"character": {"id": "ch1"}}}}
            )

        async def aclose(self) -> None:
            self.closed = True

    class ResponseAuth(httpx.Auth):
        requires_response_body = True

        def auth_flow(
            self, request: httpx.Request
        ) -> Generator[httpx.Request, httpx.Response, None]:
            yield httpx.Request(
                request.method,
                request.url,
                headers=request.headers,
                stream=request.stream,
                extensions={"timeout": request.extensions["timeout"]},
            )

    transport = UploadTransport()
    client = policy_client(
        access_token=ResponseAuth() if custom_auth else "synthetic",
        telemetry=False,
        trust_env=False,
        transport=transport,
    )
    result = client.characters.create_from_bytes_sync("character.glb", b"glTF")
    assert result.character_id == "ch1"
    assert transport.closed


@pytest.mark.parametrize("discard", ["timeout", "error"])
@pytest.mark.parametrize("status", [200, 401])
@pytest.mark.parametrize("custom_auth", [True, False])
def test_sync_upload_stops_when_policy_transport_cannot_be_released(
    monkeypatch: pytest.MonkeyPatch,
    discard: str,
    status: int,
    custom_auth: bool,
) -> None:
    monkeypatch.setattr(client_module, "POLICY_CLEANUP_TIMEOUT_SECONDS", 0.01)
    calls = []

    class StalledPolicyResponse(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"data":{"org":{"upload_limits":[]}}}'

        async def aclose(self) -> None:
            await asyncio.Event().wait()

    class StalledTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            calls.append(request)
            assert "application/json" in request.headers["content-type"]
            return httpx.Response(status, stream=StalledPolicyResponse())

        async def aclose(self) -> None:
            if discard == "error":
                raise OSError("Transport discard failed")
            await asyncio.Event().wait()

    class ResponseAuth(httpx.Auth):
        requires_response_body = True

    client = policy_client(
        access_token=ResponseAuth() if custom_auth else "synthetic",
        telemetry=False,
        trust_env=False,
        transport=StalledTransport(),
    )
    with pytest.raises(Error, match="No upload was submitted") as failure:
        client.characters.create_from_bytes_sync("character.glb", b"glTF")
    if status == 401:
        assert isinstance(failure.value, UthanaError)
        assert failure.value.status_code == 401
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["refresh", "retry"])
async def test_policy_timeout_while_refreshing_auth_can_fall_back(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    monkeypatch.setattr(org, "UPLOAD_POLICY_TIMEOUT_SECONDS", 0.01)
    requests = []

    class RefreshAuth(httpx.Auth):
        async def async_auth_flow(
            self, request: httpx.Request
        ) -> AsyncGenerator[httpx.Request, httpx.Response]:
            response = yield request
            if response.status_code == 401:
                if stage == "refresh":
                    await asyncio.Event().wait()
                yield request

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "application/json" in request.headers["content-type"]:
            if len(requests) > 1:
                assert request is requests[0]
                raise httpx.ReadTimeout("Policy retry timed out", request=request)
            return httpx.Response(401, text="Refresh required")
        return httpx.Response(
            200, json={"data": {"create_character": {"character": {"id": "ch1"}}}}
        )

    client = policy_client(
        access_token=RefreshAuth(),
        telemetry=False,
        trust_env=False,
        transport=httpx.MockTransport(handler),
    )
    result = await client.characters.create_from_bytes("character.glb", b"glTF")
    assert result.character_id == "ch1"
    assert len(requests) == (3 if stage == "retry" else 2)


@pytest.mark.asyncio
async def test_cancelling_upload_keeps_cancellation_when_policy_close_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "POLICY_CLEANUP_TIMEOUT_SECONDS", 0.01)
    reading_policy = asyncio.Event()
    requests = []

    class StalledPolicyResponse(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            reading_policy.set()
            yield b" "
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            await asyncio.Event().wait()

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, stream=StalledPolicyResponse())

    client = policy_client(
        "synthetic", telemetry=False, trust_env=False, transport=httpx.MockTransport(handler)
    )
    upload = asyncio.create_task(client.characters.create_from_bytes("character.glb", b"glTF"))
    await asyncio.wait_for(reading_policy.wait(), timeout=1)
    upload.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(upload, timeout=1)
    assert upload.cancelled()
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_upload_policy_does_not_bypass_response_memory_limit_with_custom_auth() -> None:
    requests = []

    class ResponseAuth(httpx.Auth):
        requires_response_body = True

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert "multipart/form-data" in request.headers["content-type"]
        return httpx.Response(
            200, json={"data": {"create_character": {"character": {"id": "ch1"}}}}
        )

    client = policy_client(
        access_token=ResponseAuth(),
        telemetry=False,
        trust_env=False,
        transport=httpx.MockTransport(handler),
        max_response_bytes=8,
    )
    assert await client.org.get_upload_limit("character_mesh") is None
    result = await client.characters.create_from_bytes("character.glb", b"glTF")
    assert result.character_id == "ch1"
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("standalone", [False, True])
async def test_cancellation_during_shielded_policy_close(standalone: bool) -> None:
    requests = []

    class CancellingResponse(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"data":{"org":{"upload_limits":[]}}}'

        async def aclose(self) -> None:
            scope.cancel()
            await asyncio.sleep(0)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert "application/json" in request.headers["content-type"]
        return httpx.Response(200, stream=CancellingResponse())

    client = policy_client(
        "synthetic", telemetry=False, trust_env=False, transport=httpx.MockTransport(handler)
    )
    with CancelScope() as scope:
        if standalone:
            await client.org.get_upload_limit("character_mesh")
        else:
            await client.characters.create_from_bytes("character.glb", b"glTF")
        pytest.fail("The cancelled policy check completed")
    assert scope.cancelled_caught
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_policy_http_status_errors_from_custom_auth(status: int) -> None:
    requests = []

    class StatusAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> Generator[httpx.Request, httpx.Response, None]:
            response = yield request
            response.raise_for_status()

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "application/json" in request.headers["content-type"]:
            return httpx.Response(status)
        return httpx.Response(
            200, json={"data": {"create_character": {"character": {"id": "ch1"}}}}
        )

    client = policy_client(
        access_token=StatusAuth(),
        telemetry=False,
        trust_env=False,
        transport=httpx.MockTransport(handler),
    )
    if status == 401:
        with pytest.raises(UthanaError, match="Uthana API error 401"):
            await client.characters.create_from_bytes("character.glb", b"glTF")
        assert len(requests) == 1
    else:
        result = await client.characters.create_from_bytes("character.glb", b"glTF")
        assert result.character_id == "ch1"
        assert len(requests) == 2


@pytest.mark.asyncio
async def test_injected_transport_is_reserved_for_the_upload() -> None:
    class SingleUseTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.closed = False
            self.calls: list[httpx.Request] = []

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert not self.closed
            self.calls.append(request)
            assert "multipart/form-data" in request.headers["content-type"]
            return httpx.Response(
                200, json={"data": {"create_character": {"character": {"id": "ch1"}}}}
            )

        async def aclose(self) -> None:
            self.closed = True

    transport = SingleUseTransport()
    client = Uthana("synthetic", telemetry=False, trust_env=False, transport=transport)
    assert await client.org.get_upload_limit("character_mesh") is None
    with pytest.raises(ValueError, match="max_bytes"):
        await client.characters.create_from_bytes("character.glb", b"glTF", max_bytes=3)
    assert not transport.calls
    assert not transport.closed

    result = await client.characters.create_from_bytes("character.glb", b"glTF")
    assert result.character_id == "ch1"
    assert len(transport.calls) == 1


def test_sync_policy_lookup_forwards_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == 1
        return httpx.Response(
            200,
            json={
                "data": {
                    "org": {"upload_limits": [{"category": "character_mesh", "max_bytes": 42}]}
                }
            },
        )

    client = policy_client(
        "synthetic", telemetry=False, trust_env=False, transport=httpx.MockTransport(handler)
    )
    assert client.org.get_upload_limit_sync("character_mesh", timeout=1) == 42


@pytest.mark.asyncio
@pytest.mark.parametrize("input_kind", ["missing", "empty", "oversized"])
async def test_invalid_image_path_preserves_the_injected_transport(
    tmp_path: Path, input_kind: str
) -> None:
    class SingleUseTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.closed = False

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert not self.closed
            if "multipart/form-data" in request.headers["content-type"]:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "create_image_from_image": {
                                "character_id": "ch1",
                                "image": {"key": "preview"},
                            }
                        }
                    },
                )
            return httpx.Response(
                200, json={"data": {"create_character_from_image": {"character": {"id": "ch1"}}}}
            )

        async def aclose(self) -> None:
            self.closed = True

    transport = SingleUseTransport()
    client = Uthana("synthetic", telemetry=False, trust_env=False, transport=transport)
    source = tmp_path / "reference.png"
    if input_kind != "missing":
        source.write_bytes(b"" if input_kind == "empty" else b"too large")
    with pytest.raises(FileNotFoundError if input_kind == "missing" else ValueError):
        await client.characters.create_from_image(str(source), max_bytes=3)
    assert not transport.closed

    source.write_bytes(b"ok")
    result = await client.characters.create_from_image(str(source), max_bytes=3)
    assert result.character["id"] == "ch1"


@pytest.mark.parametrize("is_unrelated_error", [True, False])
@pytest.mark.parametrize("http_status", [200, 400])
def test_sync_policy_lookup_allows_only_unsupported_metadata_to_fall_back(
    is_unrelated_error: bool,
    http_status: int,
) -> None:
    errors = [{"message": 'Cannot query field "upload_limits" on type "Org".'}]
    if is_unrelated_error:
        errors.append({"message": "Organization access denied"})

    client = policy_client(
        "synthetic",
        telemetry=False,
        trust_env=False,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(http_status, json={"errors": errors})
        ),
    )
    if is_unrelated_error:
        with pytest.raises(UthanaError, match="Organization access denied"):
            client.org.get_upload_limit_sync("character_mesh")
    else:
        assert client.org.get_upload_limit_sync("character_mesh") is None


@pytest.mark.asyncio
async def test_standalone_policy_lookup_preserves_custom_auth_status() -> None:
    class StatusAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> Generator[httpx.Request, httpx.Response, None]:
            response = yield request
            response.raise_for_status()

    client = policy_client(
        access_token=StatusAuth(),
        telemetry=False,
        trust_env=False,
        transport=httpx.MockTransport(lambda _: httpx.Response(401)),
    )
    with pytest.raises(UthanaError, match="Uthana API error 401") as failure:
        await client.org.get_upload_limit("character_mesh")
    assert failure.value.status_code == 401
    assert failure.value.kind == "http"


def test_sync_standalone_policy_lookup_preserves_custom_auth_status() -> None:
    class StatusAuth(httpx.Auth):
        def auth_flow(
            self, request: httpx.Request
        ) -> Generator[httpx.Request, httpx.Response, None]:
            response = yield request
            response.raise_for_status()

    client = policy_client(
        access_token=StatusAuth(),
        telemetry=False,
        trust_env=False,
        transport=httpx.MockTransport(lambda _: httpx.Response(401)),
    )
    with pytest.raises(UthanaError, match="Uthana API error 401") as failure:
        client.org.get_upload_limit_sync("character_mesh")
    assert failure.value.status_code == 401
    assert failure.value.kind == "http"


def test_standalone_policy_lookup_handles_buffered_missing_field() -> None:
    class StatusAuth(httpx.Auth):
        requires_response_body = True

        def auth_flow(
            self, request: httpx.Request
        ) -> Generator[httpx.Request, httpx.Response, None]:
            response = yield request
            response.raise_for_status()

    client = policy_client(
        access_token=StatusAuth(),
        telemetry=False,
        trust_env=False,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                400,
                json={"errors": [{"message": 'Cannot query field "upload_limits" on type "Org".'}]},
            )
        ),
    )
    assert client.org.get_upload_limit_sync("character_mesh") is None
