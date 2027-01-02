# (c) Copyright 2026 Uthana, Inc. All Rights Reserved

from __future__ import annotations

import json
import re
import sys
import uuid
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from importlib.metadata import version as _pkg_version
from typing import AsyncIterator, BinaryIO, Generator, TypeVar, cast, overload

import httpx
from anyio import fail_after, get_cancelled_exc_class, move_on_after

from .graphql import q
from .models import models
from .modules import (
    CharactersModule,
    ItpModule,
    JobsModule,
    MotionsModule,
    OrgModule,
    TtmModule,
    VtmModule,
)
from .modules._base import paid_submission, submitted_record
from .types import (
    DEFAULT_TIMEOUT,
    CreateCharacterResult,
    Error,
    ModelType,
    OutputFormat,
    UthanaError,
)

_T = TypeVar("_T")


class _BearerAuth(httpx.Auth):
    def __init__(self, token: str) -> None:
        self._token = token

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


POLICY_CLEANUP_TIMEOUT_SECONDS = 1


class _PolicyResponseCleanupError(Error):
    """The policy connection could not be released safely."""

    def __init__(self, status_code: int, *, cancellation: BaseException | None = None) -> None:
        self.status_code = status_code
        self.cancellation = cancellation
        super().__init__("Could not release the upload policy response. No upload was submitted.")


def _unauthenticated_upload_policy_error() -> UthanaError:
    return UthanaError(
        401, "Upload policy request was not authenticated. No upload was submitted.", kind="http"
    )


class _DeadlineResponseStream(httpx.AsyncByteStream):
    """Allow HTTPX to release the response even after the read deadline."""

    def __init__(self, stream: httpx.AsyncByteStream, *, status_code: int) -> None:
        self._stream = stream
        self._status_code = status_code
        self.read_failed = False
        self.cleanup_failed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for part in self._stream:
                yield part
        except (get_cancelled_exc_class(), httpx.RequestError, TimeoutError):
            self.read_failed = True
            raise

    async def aclose(self) -> None:
        is_cancellation_pending = isinstance(sys.exc_info()[1], get_cancelled_exc_class())
        try:
            with fail_after(POLICY_CLEANUP_TIMEOUT_SECONDS, shield=True):
                await self._stream.aclose()
        except get_cancelled_exc_class():
            self.cleanup_failed = True
            raise
        except Exception:
            self.cleanup_failed = True
            if not is_cancellation_pending:
                raise _PolicyResponseCleanupError(self._status_code) from None
            # Preserve the cancellation already unwinding HTTPX's response context.


class Uthana:
    """Main client for the Uthana API. Use modules for organized access:

    - ttm: text to motion
    - vtm: video to motion
    - itp: image to pose
    - characters: character management
    - motions: motion management
    - org: user and organization info
    - jobs: async job polling
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        access_token: str | httpx.Auth | None = None,
        domain: str | None = None,
        timeout: float | httpx.Timeout = DEFAULT_TIMEOUT,
        telemetry: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
        trust_env: bool = True,
        max_response_bytes: int | None = None,
        max_mutation_response_bytes: int | None = None,
    ) -> None:
        """Create an Uthana client.

        Args:
            api_key: Your Uthana API key from account settings.
            access_token: Delegated bearer token or HTTPX refreshable Auth; exclusive with api_key.
            domain: API host (e.g. "uthana.com"). Defaults to production when omitted.
            timeout: Request timeout in seconds or an HTTPX timeout configuration.
            telemetry: Log initialization when true; false avoids constructor network calls.
            transport: Optional transport for async API requests, including offline tests.
            trust_env: Honor HTTP proxy and certificate environment variables when true.
            max_response_bytes: Maximum decoded GraphQL query response size; None is unlimited.
            max_mutation_response_bytes: Optional separate mutation response limit. Exceeding
                it raises kind="uncertain": the operation may have succeeded; do not resubmit
                without reconciling the result. Mutations are unlimited by default.
        """
        self._auth: httpx.Auth
        if access_token is not None:
            if api_key is not None:
                raise ValueError("Supply either api_key or access_token, not both")
            if isinstance(access_token, httpx.Auth):
                self._auth = access_token
            else:
                if isinstance(access_token, str):
                    access_token = access_token.strip()
                is_valid_access_token = (
                    isinstance(access_token, str)
                    and bool(access_token)
                    and not any(character.isspace() for character in access_token)
                )
                if not is_valid_access_token:
                    raise ValueError("access_token must be non-empty and without whitespace")
                self._auth = _BearerAuth(access_token)
        else:
            if api_key is None:
                raise ValueError("Supply api_key or access_token")
            self._auth = httpx.BasicAuth(api_key, "")
        domain = domain or "uthana.com"
        self.base_url = f"https://{domain}"
        self.graphql_url = f"{self.base_url}/graphql"
        self._api_key = api_key
        self._timeout = timeout
        self._transport = transport
        self._trust_env = trust_env
        self._validate_response_limit(max_response_bytes)
        self._validate_response_limit(max_mutation_response_bytes)
        self._max_response_bytes = max_response_bytes
        self._can_read_upload_policy = transport is None and (
            max_response_bytes is None or not isinstance(access_token, httpx.Auth)
        )
        self._max_mutation_response_bytes = max_mutation_response_bytes
        self.session = httpx.Client(
            auth=self._auth, timeout=timeout, trust_env=trust_env, follow_redirects=False
        )
        if telemetry:
            self._log_init()

        self.ttm = TtmModule(self)
        self.vtm = VtmModule(self)
        self.itp = ItpModule(self)
        self.characters = CharactersModule(self)
        self.motions = MotionsModule(self)
        self.org = OrgModule(self)
        self.jobs = JobsModule(self)

    def _log_init(self) -> dict:
        """Log client initialization to Uthana analytics."""
        app = "uthana-python"
        version = _pkg_version("uthana")
        headers = {"User-Agent": f"{app}/{version}"}
        r = self.session.post(self.graphql_url, json={"query": "{user{id}}"}, headers=headers)
        r.raise_for_status()
        data = r.json().get("data") or {}
        user = data.get("user") or {}
        uid = user.get("id") if isinstance(user, dict) else None

        anon_id = "00000000" + str(uuid.uuid1(clock_seq=1))[8:]

        evt: dict[str, str | None | dict[str, str]] = {
            "type": "track",
            "event": "initialized",
            "app": app,
            "userId": uid,
            "anonymousId": anon_id,
            "meta": {},
        }

        r = self.session.post(f"{self.base_url}/event", json=evt, headers=headers)
        r.raise_for_status()
        return cast(dict, r.json())

    def close(self) -> None:
        """Close the synchronous session owned by this client."""
        self.session.close()

    @staticmethod
    def _validate_response_limit(value: int | None) -> None:
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError("Response byte limits must be positive integers or None")

    @staticmethod
    def _invalid_error_body(response: httpx.Response, body: bytes, envelope: dict | None) -> bool:
        media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if envelope is not None:
            if media_type == "application/graphql-response+json":
                return "data" not in envelope and "errors" not in envelope
            return not envelope
        return (
            media_type == "application/json"
            or media_type.endswith("+json")
            or body.decode("utf-8-sig", errors="replace").lstrip().startswith(("{", "["))
        )

    @staticmethod
    def _error_response_data(body: bytes) -> dict | None:
        try:
            result = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return None
        return result if isinstance(result, dict) else None

    def _new_http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            auth=self._auth,
            timeout=self._timeout,
            transport=self._transport,
            trust_env=self._trust_env,
            follow_redirects=False,
        )

    @asynccontextmanager
    async def _upload_http_client(self) -> AsyncIterator[httpx.AsyncClient]:
        async with AsyncExitStack() as clients:
            http_client = await clients.enter_async_context(self._new_http_client())
            try:
                yield http_client
            except _PolicyResponseCleanupError as error:
                # Discard the unsafe transport without waiting indefinitely for it.
                with (
                    suppress(Exception),
                    move_on_after(POLICY_CLEANUP_TIMEOUT_SECONDS, shield=True),
                ):
                    await clients.aclose()
                if error.cancellation is not None:
                    raise error.cancellation from None
                if error.status_code == 401:
                    raise UthanaError(
                        401,
                        "Could not release the HTTP 401 policy response. No upload was submitted.",
                        kind="http",
                    ) from None
                raise

    async def _request_bytes(
        self,
        method: str,
        url: str,
        *,
        max_bytes: int | None = None,
        mutating: bool = False,
        strict_errors: bool = False,
        http_client: httpx.AsyncClient | None = None,
        deadline: float | None = None,
        **kwargs,
    ) -> bytes:
        """Read a response with optional decoded-byte bounds and no automatic retries.

        Use a fresh client unless a workflow supplies one for sequential requests. HTTPX
        transport failures are preserved so callers can distinguish connection failures from ambiguous
        failures after a write. Redirects are never followed, including for authenticated URLs.
        """
        self._validate_response_limit(max_bytes)
        context = nullcontext(http_client) if http_client is not None else self._new_http_client()
        deadline_scope = fail_after(deadline) if deadline is not None else nullcontext()
        policy_status: int | None = None
        observed_policy_response: httpx.Response | None = None

        async def reset_policy_response(request: httpx.Request) -> None:
            # An auth retry can reuse the same Request object.
            nonlocal observed_policy_response
            observed_policy_response = None

        async def protect_policy_response(response: httpx.Response) -> None:
            # Response hooks run before an HTTPX auth flow can consume the body.
            nonlocal observed_policy_response
            observed_policy_response = response
            if isinstance(response.stream, httpx.AsyncByteStream):
                response.stream = _DeadlineResponseStream(
                    response.stream, status_code=response.status_code
                )

        def policy_cleanup_failed() -> bool:
            if observed_policy_response is None:
                return False
            stream = observed_policy_response.stream
            return isinstance(stream, _DeadlineResponseStream) and stream.cleanup_failed

        def policy_denied_authentication(failure: Exception) -> bool:
            if policy_status == 401:
                return True
            # Some auth flows read the response before yielding a final result. A failed
            # read of a 401 is different from an interrupted refresh after a complete read.
            if observed_policy_response is None or observed_policy_response.status_code != 401:
                return False
            stream = observed_policy_response.stream
            if isinstance(stream, _DeadlineResponseStream) and stream.read_failed:
                return True
            if isinstance(failure, httpx.RequestError):
                with suppress(RuntimeError):  # HTTPX may raise before attaching a request.
                    return failure.request is observed_policy_response.request
            return False

        try:
            async with context as client, AsyncExitStack() as responses:
                if http_client is not None:
                    # Reuse the connection without carrying cookies across GraphQL operations.
                    client.cookies.clear()
                if deadline is not None:
                    request_hooks = client.event_hooks["request"]
                    request_hooks.append(reset_policy_response)
                    responses.callback(request_hooks.remove, reset_policy_response)
                    response_hooks = client.event_hooks["response"]
                    response_hooks.append(protect_policy_response)
                    responses.callback(response_hooks.remove, protect_policy_response)
                # Let the response close outside the deadline before a shared client is reused.
                with deadline_scope:
                    response = await responses.enter_async_context(
                        client.stream(method, url, follow_redirects=False, **kwargs)
                    )
                    if deadline is not None:
                        # Only this response has finished the HTTPX authorization flow.
                        policy_status = response.status_code
                    body = bytearray()
                    # A partial HTTP error may hide a paid job receipt. Check for
                    # overflow, including a separate chunk after an exact fit.
                    truncated: bool | None = False
                    error_limit = min(max_bytes, 65536) if max_bytes is not None else 65536
                    # Inspect paid error bytes as they arrive, even if the server stalls before EOF.
                    chunk_size = None if strict_errors and not response.is_success else 65536
                    async for part in response.aiter_bytes(chunk_size=chunk_size):
                        if not response.is_success:
                            remaining = error_limit - len(body)
                            body.extend(part[:remaining])
                            if len(part) > remaining:
                                truncated = True
                                break
                            if not strict_errors and len(body) == error_limit:
                                truncated = None  # Stop without waiting for EOF.
                                break
                        else:
                            if max_bytes is not None and len(part) > max_bytes - len(body):
                                raise UthanaError(
                                    response.status_code,
                                    (
                                        "Mutation response exceeded the configured byte limit; "
                                        "the operation may have succeeded. Inspect the result "
                                        "before resubmitting."
                                        if mutating
                                        else "Response exceeded the configured byte limit"
                                    ),
                                    kind="uncertain" if mutating else "response_too_large",
                                )
                            body.extend(part)
                    data = bytes(body)
                    if not response.is_success:
                        envelope = (
                            None if strict_errors and truncated else self._error_response_data(data)
                        )
                        if (
                            strict_errors
                            and not truncated
                            and self._invalid_error_body(response, data, envelope)
                        ):
                            raise UthanaError(
                                response.status_code,
                                "Unreadable submission response. Check existing jobs or motions "
                                "before resubmitting.",
                                kind="uncertain",
                                response_truncated=False,
                            )
                        raise UthanaError(
                            response.status_code,
                            data.decode("utf-8", errors="replace"),
                            kind="http",
                            response_data=envelope,
                            response_truncated=truncated,
                        )
                    return data

        except get_cancelled_exc_class() as error:
            if observed_policy_response is not None and policy_cleanup_failed():
                raise _PolicyResponseCleanupError(
                    observed_policy_response.status_code, cancellation=error
                ) from None
            raise
        except httpx.HTTPStatusError as error:
            # A custom auth flow can reject the policy response before yielding it.
            if error.response is observed_policy_response:
                try:
                    buffered = error.response.content[:65536]
                except httpx.ResponseNotRead:
                    buffered = b""
                raise UthanaError(
                    error.response.status_code,
                    error.response.reason_phrase,
                    kind="http",
                    response_data=self._error_response_data(buffered),
                ) from None
            raise
        except (TimeoutError, httpx.RequestError) as error:
            if observed_policy_response is not None and policy_cleanup_failed():
                raise _PolicyResponseCleanupError(observed_policy_response.status_code) from None
            if policy_denied_authentication(error):
                raise _unauthenticated_upload_policy_error() from None
            raise

    @overload
    async def _graphql(
        self,
        query: str,
        variables: dict | None = None,
        *,
        path: str | None = None,
        path_default: object = None,
        submission_field: str | None = None,
        return_type: None = None,
        upload: tuple[str, bytes | BinaryIO] | None = None,
        timeout: float | httpx.Timeout | None = None,
        http_client: httpx.AsyncClient | None = None,
        deadline: float | None = None,
    ) -> dict: ...

    @overload
    async def _graphql(
        self,
        query: str,
        variables: dict | None = None,
        *,
        path: str | None = None,
        path_default: object = None,
        submission_field: str | None = None,
        return_type: type[_T],
        upload: tuple[str, bytes | BinaryIO] | None = None,
        timeout: float | httpx.Timeout | None = None,
        http_client: httpx.AsyncClient | None = None,
        deadline: float | None = None,
    ) -> _T: ...

    async def _graphql(
        self,
        query: str,
        variables: dict | None = None,
        *,
        path: str | None = None,
        path_default: object = None,
        submission_field: str | None = None,
        return_type: type[_T] | None = None,
        upload: tuple[str, bytes | BinaryIO] | None = None,
        timeout: float | httpx.Timeout | None = None,
        http_client: httpx.AsyncClient | None = None,
        deadline: float | None = None,
    ) -> dict | _T:
        """Execute a single GraphQL operation with optional upload and timeout.

        Query responses use the read limit; mutations use a separate opt-in limit.
        Strip leading GraphQL ignored tokens before identifying a read operation.
        Unrecognized/fragment-first documents conservatively use mutation handling.
        No operationName is sent, so multi-operation documents cannot execute.
        """
        document = re.sub(r"\A(?:[\s,\ufeff]|#[^\r\n]*)*", "", query)
        mutating = re.match(r"(?:query\b|\{)", document) is None
        response_limit = self._max_mutation_response_bytes if mutating else self._max_response_bytes
        operation = {"query": query, "variables": variables or {}}
        kwargs: dict = {"json": operation}
        if upload is not None:
            filename, content = upload
            kwargs = {
                "data": {
                    "operations": json.dumps(operation),
                    "map": json.dumps({"0": ["variables.file"]}),
                },
                "files": {"0": (filename, content, "application/octet-stream")},
            }
        kwargs["headers"] = {"Accept": "application/json"}
        if timeout is not None:
            kwargs["timeout"] = timeout
        if http_client is not None:
            kwargs["http_client"] = http_client
        if deadline is not None:
            kwargs["deadline"] = deadline
        strict_errors = submission_field is not None
        with paid_submission(submission_field) if submission_field else nullcontext():
            body = await self._request_bytes(
                "POST",
                self.graphql_url,
                max_bytes=response_limit,
                mutating=mutating,
                strict_errors=strict_errors,
                **kwargs,
            )
            result = self._validate_graphql_response(
                self._error_response_data(body),
                200,
                mutating=mutating,
                strict_errors=strict_errors,
            )
        data = result["data"]
        if path is not None:
            default = path_default if path_default is not None else {}
            for key in path.split("."):
                if not isinstance(data, dict):
                    data = default
                    break
                data = data.get(key, default)
            if data is None and path_default is not None:
                data = path_default
        if return_type is not None:
            return cast(_T, data)
        return cast(dict, data)

    @staticmethod
    def _validate_graphql_response(
        result: object, status_code: int, *, mutating: bool = False, strict_errors: bool = False
    ) -> dict:
        if isinstance(result, dict) and (
            result.get("errors") or (strict_errors and "errors" in result)
        ):
            raise UthanaError(
                400,
                f"GraphQL errors: {result['errors']}",
                kind="graphql",
                response_data=result,
            )
        if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
            if mutating:
                raise UthanaError(
                    status_code,
                    "The mutation returned an invalid response and may have succeeded. "
                    "Inspect existing work before resubmitting.",
                    kind="uncertain",
                )
            raise UthanaError(status_code, "Invalid GraphQL response", kind="invalid_response")
        return result

    def _check_response(self, response: httpx.Response) -> dict:
        """Validate a previously buffered response and raise structured API errors."""
        try:
            result = response.json()
        except (ValueError, UnicodeDecodeError):
            result = None
        if not response.is_success:
            raise UthanaError(
                response.status_code,
                response.text,
                kind="http",
                response_data=result if isinstance(result, dict) else None,
            )
        return self._validate_graphql_response(result, response.status_code)

    def _motion_url(
        self,
        *,
        character_id: str,
        motion_id: str,
        output_format: OutputFormat,
        fps: int | None,
        no_mesh: bool | None,
        in_place: bool | None = None,
        roblox_compatible: bool | None = None,
        speed_multiplier: float | None = None,
        torso_only: bool | None = None,
    ) -> str:
        """Build the download URL for a motion file."""
        ext = output_format.lower()
        url = f"{self.base_url}/motion/file/motion_viewer/{character_id}/{motion_id}/{ext}/{character_id}-{motion_id}.{ext}"
        options = []
        if fps is not None:
            options.append(f"fps={fps}")
        if no_mesh is not None:
            options.append(f"no_mesh={'true' if no_mesh else 'false'}")
        for key, value in (
            ("in_place", in_place),
            ("roblox_compatible", roblox_compatible),
            ("torso_only", torso_only),
        ):
            if value is not None:
                options.append(f"{key}={'true' if value else 'false'}")
        if speed_multiplier is not None:
            options.append(f"speed_multiplier={speed_multiplier}")
        if options:
            url += f"?{'&'.join(options)}"
        return url

    def _build_character_output(self, *, result: dict, ext: str) -> CreateCharacterResult:
        """Parse create_character response into CreateCharacterResult."""
        submission = result["data"].get("create_character")
        character_id = submitted_record(submission, "character")["id"]

        url = f"{self.base_url}/motion/bundle/{character_id}/character.{ext}"
        return CreateCharacterResult(
            url=url,
            character_id=character_id,
            auto_rig_confidence=submission.get("auto_rig_confidence"),
            message=submission.get("message"),
        )

    @staticmethod
    def _prepare_text_to_motion_vqvae_v1(
        *,
        prompt: str,
        character_id: str | None,
        foot_ik: bool | None,
        model: str,
    ) -> dict:
        """Build variables for text-to-motion-1.0 mutation."""
        return {
            "prompt": prompt,
            "character_id": character_id,
            "model": model,
            "foot_ik": foot_ik,
        }

    @staticmethod
    def _prepare_text_to_motion_diffusion_v2(
        *,
        prompt: str,
        character_id: str | None,
        foot_ik: bool | None,
        cfg_scale: float | None,
        length: float | None,
        seed: int | None,
        internal_ik: bool | None,
        model: str,
    ) -> dict:
        """Build variables for text-to-motion-2.0 mutation."""
        return {
            "prompt": prompt,
            "character_id": character_id,
            "model": model,
            "foot_ik": foot_ik,
            "cfg_scale": cfg_scale,
            "length": length,
            "seed": seed,
            "retargeting_ik": internal_ik,
        }

    def _prepare_and_select_text_to_motion(
        self,
        *,
        model: ModelType,
        prompt: str,
        character_id: str | None,
        foot_ik: bool | None,
        length: float | None,
        cfg_scale: float | None,
        seed: int | None,
        internal_ik: bool | None,
    ) -> tuple[str, dict]:
        """Normalize model, route to the correct mutation, and build variables."""
        from .utils import normalize_model_name

        if model == "auto":
            model = cast(ModelType, models.ttm.default)
        canonical = normalize_model_name(str(model))
        if canonical == "text-to-motion":
            variables = self._prepare_text_to_motion_vqvae_v1(
                prompt=prompt, character_id=character_id, foot_ik=foot_ik, model=canonical
            )
            return q.TEXT_TO_MOTION_VQVAE_V1, variables
        elif canonical == "text-to-motion-bucmd":
            variables = self._prepare_text_to_motion_diffusion_v2(
                prompt=prompt,
                character_id=character_id,
                foot_ik=foot_ik,
                cfg_scale=cfg_scale,
                length=length,
                seed=seed,
                internal_ik=internal_ik,
                model=canonical,
            )
            return q.TEXT_TO_MOTION_DIFFUSION_V2, variables
        else:
            raise ValueError(
                f"Unknown model: {model!r}. Must be one of: text-to-motion-1.0, text-to-motion-2.0,"
                " vqvae-v1, diffusion-v2, text-to-motion, text-to-motion-bucmd."
            )


# Backwards compatibility alias
Client = Uthana
