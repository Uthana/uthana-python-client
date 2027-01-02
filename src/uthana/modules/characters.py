# (c) Copyright 2026 Uthana, Inc. All Rights Reserved

"""Character management: upload, list, download, generate previews, rename, delete, and restore."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from contextlib import AsyncExitStack
from typing import BinaryIO, Callable, List, Optional, overload
from urllib.parse import quote

import httpx

from ..graphql import q
from ..types import (
    DEFAULT_OUTPUT_FORMAT,
    AssetOrder,
    AssetSource,
    Character,
    CharacterPage,
    CharacterPreviewResult,
    CreateCharacterResult,
    CreateFromGeneratedImageResult,
    OutputFormat,
    UthanaError,
)
from ..utils import _validate_upload_limit, prepare_create_character
from ._base import _BaseModule, submitted_record

DEFAULT_IMAGE_SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024


def _preview_receipt(data: object, *, prompt: str | None = None) -> CharacterPreviewResult:
    """Uploads return a single image. Prompt submissions return a list of choices."""
    receipt = data if isinstance(data, dict) else {}
    character_id = receipt.get("character_id")
    images = receipt.get("images") if prompt is not None else [receipt.get("image")]
    if (
        not isinstance(character_id, str)
        or not character_id.strip()
        or not isinstance(images, list)
        or not images
        or not all(
            isinstance(image, dict) and isinstance(image.get("key"), str) and image["key"].strip()
            for image in images
        )
    ):
        raise UthanaError(
            502,
            "Character preview returned an invalid character ID or image key. "
            "Check existing work before resubmitting.",
            kind="uncertain",
        )
    return CharacterPreviewResult(character_id=character_id, previews=images, prompt=prompt or "")


class CharactersModule(_BaseModule):
    """Character management: upload, list, download, previews, rename, delete, and restore."""

    async def create_from_file(
        self,
        file: str,
        *,
        auto_rig: bool | None = None,
        front_facing: bool | None = None,
        rerig_target: str | None = None,
        include_fingers: bool | None = None,
        auto_rig_strip_namespace: bool | None = None,
        auto_rig_feet_on_floor: bool | None = None,
        name: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_bytes: int | None = None,
    ) -> CreateCharacterResult:
        """Upload a GLB or FBX and optionally auto-rig.

        Streams the source by default, checks the organization's upload limit, and preserves
        the client's configured timeout. An explicit ``max_bytes`` instead reads a
        bounded snapshot with the byte upload's 360-second phase timeout (15 seconds
        to connect). Set ``timeout`` to override either path's timeout.
        """
        if not file:
            raise UthanaError(400, "file is required (.glb or .fbx)")
        _validate_upload_limit(max_bytes)
        variables, source_name, ext, _ = prepare_create_character(
            file,
            auto_rig,
            front_facing,
            rerig_target,
            include_fingers,
            auto_rig_strip_namespace,
            auto_rig_feet_on_floor,
        )
        if name is not None:
            variables["name"] = name
        with open(file, "rb") as source:
            if max_bytes is None:
                async with self._client._upload_http_client() as http_client:
                    await self._client.org._check_upload_size(
                        "character_mesh",
                        os.fstat(source.fileno()).st_size,
                        timeout=timeout,
                        http_client=http_client,
                    )
                    data = await self._client._graphql(
                        *q.create_character(variables),
                        submission_field="create_character",
                        upload=(f"{source_name}.{ext}", source),
                        timeout=timeout,
                        http_client=http_client,
                    )
                return self._client._build_character_output(result={"data": data}, ext=ext)
            content = source.read(max_bytes + 1)
        return await self.create_from_bytes(
            f"{source_name}.{ext}",
            content,
            name=source_name if name is None else name,
            auto_rig=auto_rig,
            front_facing=front_facing,
            rerig_target=rerig_target,
            include_fingers=include_fingers,
            auto_rig_strip_namespace=auto_rig_strip_namespace,
            auto_rig_feet_on_floor=auto_rig_feet_on_floor,
            timeout=timeout,
            max_bytes=max_bytes,
        )

    def create_from_file_sync(
        self,
        file: str,
        *,
        auto_rig: bool | None = None,
        front_facing: bool | None = None,
        rerig_target: str | None = None,
        include_fingers: bool | None = None,
        auto_rig_strip_namespace: bool | None = None,
        auto_rig_feet_on_floor: bool | None = None,
        name: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_bytes: int | None = None,
    ) -> CreateCharacterResult:
        """Upload a GLB or FBX and optionally auto-rig (sync)."""
        return asyncio.run(
            self.create_from_file(
                file,
                auto_rig=auto_rig,
                front_facing=front_facing,
                rerig_target=rerig_target,
                include_fingers=include_fingers,
                auto_rig_strip_namespace=auto_rig_strip_namespace,
                auto_rig_feet_on_floor=auto_rig_feet_on_floor,
                name=name,
                timeout=timeout,
                max_bytes=max_bytes,
            )
        )

    async def create_from_bytes(
        self,
        filename: str,
        content: bytes,
        *,
        name: str | None = None,
        auto_rig: bool | None = None,
        front_facing: bool | None = None,
        rerig_target: str | None = None,
        include_fingers: bool | None = None,
        auto_rig_strip_namespace: bool | None = None,
        auto_rig_feet_on_floor: bool | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_bytes: int | None = 128 * 1024 * 1024,
    ) -> CreateCharacterResult:
        """Upload an existing byte snapshot without reopening its source file.

        ``filename`` supplies the format and default name; an explicit ``name`` is
        preserved exactly. Returns backend compatibility warnings in ``message``.
        The default timeout includes the backend's synchronous character processing.
        """
        _validate_upload_limit(max_bytes)
        if not isinstance(content, bytes) or not content:
            raise ValueError("Character upload content must be nonempty bytes")
        if max_bytes is not None and len(content) > max_bytes:
            raise ValueError("Character upload exceeds max_bytes")
        filename = os.path.basename(filename)
        stem, extension = os.path.splitext(filename)
        ext = extension.lstrip(".").lower()
        if ext not in ("glb", "fbx"):
            raise ValueError("Character filename must use .glb or .fbx")
        variables = {
            "file": None,
            "name": stem if name is None else name,
            "auto_rig": auto_rig,
            "auto_rig_front_facing": front_facing,
            "rerig_target": rerig_target,
            "include_fingers": include_fingers,
            "auto_rig_strip_namespace": auto_rig_strip_namespace,
            "auto_rig_feet_on_floor": auto_rig_feet_on_floor,
        }
        async with self._client._upload_http_client() as http_client:
            await self._client.org._check_upload_size(
                "character_mesh", len(content), timeout=timeout, http_client=http_client
            )
            data = await self._client._graphql(
                *q.create_character(variables),
                submission_field="create_character",
                upload=(filename, content),
                timeout=httpx.Timeout(360, connect=15) if timeout is None else timeout,
                http_client=http_client,
            )
        return self._client._build_character_output(result={"data": data}, ext=ext)

    def create_from_bytes_sync(
        self,
        filename: str,
        content: bytes,
        *,
        name: str | None = None,
        auto_rig: bool | None = None,
        front_facing: bool | None = None,
        rerig_target: str | None = None,
        include_fingers: bool | None = None,
        auto_rig_strip_namespace: bool | None = None,
        auto_rig_feet_on_floor: bool | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_bytes: int | None = 128 * 1024 * 1024,
    ) -> CreateCharacterResult:
        """Upload a character byte snapshot (sync)."""
        return asyncio.run(
            self.create_from_bytes(
                filename,
                content,
                name=name,
                auto_rig=auto_rig,
                front_facing=front_facing,
                rerig_target=rerig_target,
                include_fingers=include_fingers,
                auto_rig_strip_namespace=auto_rig_strip_namespace,
                auto_rig_feet_on_floor=auto_rig_feet_on_floor,
                timeout=timeout,
                max_bytes=max_bytes,
            )
        )

    async def metadata(self, character_id: str, *, max_bytes: int | None = None) -> dict:
        """Get character rig metadata used to validate character-specific edits."""
        url = f"{self._client.base_url}/motion/metadata/{quote(character_id, safe='')}"
        data = await self._client._request_bytes("GET", url, max_bytes=max_bytes)
        try:
            result = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            raise UthanaError(
                502, "Invalid character metadata response", kind="invalid_response"
            ) from None
        if not isinstance(result, dict):
            raise UthanaError(502, "Invalid character metadata response", kind="invalid_response")
        return result

    def metadata_sync(self, character_id: str, *, max_bytes: int | None = None) -> dict:
        """Get character rig metadata (sync)."""
        return asyncio.run(self.metadata(character_id, max_bytes=max_bytes))

    @overload
    async def create_from_prompt(
        self,
        *,
        prompt: str,
        name: str | None = None,
        on_previews_ready: Callable,
    ) -> CreateFromGeneratedImageResult: ...

    @overload
    async def create_from_prompt(
        self,
        *,
        prompt: str,
        name: str | None = None,
        on_previews_ready: None = None,
    ) -> CharacterPreviewResult: ...

    async def create_from_prompt(
        self,
        *,
        prompt: str,
        name: str | None = None,
        on_previews_ready: Optional[Callable] = None,
    ) -> CharacterPreviewResult | CreateFromGeneratedImageResult:
        """Generate a character from a text prompt.

        Without on_previews_ready, returns CharacterPreviewResult; call generate_from_image to
        finalize. With on_previews_ready, the callback returns a preview key and this returns
        CreateFromGeneratedImageResult.
        """
        if not prompt:
            raise UthanaError(400, "prompt is required")
        data = await self._client._graphql(
            q.CREATE_IMAGE_FROM_TEXT,
            {"prompt": prompt},
            path="create_image_from_text",
            submission_field="create_image_from_text",
        )
        pending = _preview_receipt(data, prompt=prompt)
        if on_previews_ready is None:
            return pending
        keys = {image["key"] for image in pending.previews}
        raw = on_previews_ready(pending.previews)
        key = (await raw) if inspect.isawaitable(raw) else raw
        if not isinstance(key, str) or key not in keys:
            raise UthanaError(400, "Select an image key from the returned previews")
        return await self._finalize_from_image(pending.character_id, key, name, prompt=prompt)

    @overload
    def create_from_prompt_sync(
        self,
        *,
        prompt: str,
        name: str | None = None,
        on_previews_ready: Callable,
    ) -> CreateFromGeneratedImageResult: ...

    @overload
    def create_from_prompt_sync(
        self,
        *,
        prompt: str,
        name: str | None = None,
        on_previews_ready: None = None,
    ) -> CharacterPreviewResult: ...

    def create_from_prompt_sync(
        self,
        *,
        prompt: str,
        name: str | None = None,
        on_previews_ready: Optional[Callable] = None,
    ) -> CharacterPreviewResult | CreateFromGeneratedImageResult:
        """Generate a character from a text prompt (sync)."""
        if on_previews_ready is None:
            # PRAGMA: Need to branch to keep mypy from inferring asyncio.run(..., object).
            return asyncio.run(
                self.create_from_prompt(prompt=prompt, name=name, on_previews_ready=None)
            )
        return asyncio.run(
            self.create_from_prompt(prompt=prompt, name=name, on_previews_ready=on_previews_ready)
        )

    async def create_from_image(
        self,
        file: str,
        *,
        name: str | None = None,
        max_bytes: int | None = None,
    ) -> CreateFromGeneratedImageResult:
        """Upload a reference image (PNG/JPEG) and generate a character in one step.

        Streams the source by default and checks the organization's upload limit. An explicit
        ``max_bytes`` reads a bounded snapshot instead.
        """
        if not file:
            raise UthanaError(400, "file is required (.png, .jpg, .jpeg)")
        _validate_upload_limit(max_bytes)
        async with AsyncExitStack() as client_scope:
            with open(file, "rb") as source:
                upload_content: bytes | BinaryIO = source
                size_bytes = os.fstat(source.fileno()).st_size
                if max_bytes is not None:
                    content = source.read(max_bytes + 1)
                    if not content or len(content) > max_bytes:
                        raise ValueError("Image upload must be nonempty and fit max_bytes")
                    upload_content = content
                    size_bytes = len(content)
                http_client = await client_scope.enter_async_context(
                    self._client._upload_http_client()
                )
                await self._client.org._check_upload_size(
                    "character_image", size_bytes, http_client=http_client
                )
                data = await self._client._graphql(
                    q.CREATE_IMAGE_FROM_IMAGE,
                    {"file": None},
                    upload=(os.path.basename(file), upload_content),
                    path="create_image_from_image",
                    submission_field="create_image_from_image",
                    http_client=http_client,
                )
            pending = _preview_receipt(data)
            return await self._finalize_from_image(
                pending.character_id, pending.previews[0]["key"], name, http_client=http_client
            )

    def create_from_image_sync(
        self,
        file: str,
        *,
        name: str | None = None,
        max_bytes: int | None = None,
    ) -> CreateFromGeneratedImageResult:
        """Upload a reference image and generate a character (sync)."""
        return asyncio.run(self.create_from_image(file, name=name, max_bytes=max_bytes))

    async def prepare_from_image_bytes(
        self,
        filename: str,
        content: bytes,
        *,
        max_bytes: int = DEFAULT_IMAGE_SNAPSHOT_MAX_BYTES,
        timeout: float | httpx.Timeout | None = None,
    ) -> CharacterPreviewResult:
        """Upload an image snapshot and prepare a reference for character generation.

        This is the first stage of create_from_image. Persist the returned
        character ID and image key before explicitly calling generate_from_image.
        Preparing a reference is not proof that a rigged character exists.
        Omitted/None timeout uses 360-second HTTP phase limits, 15 seconds to connect;
        an explicit timeout overrides these limits.
        """
        if type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("Image snapshots require a positive max_bytes limit")
        if not isinstance(filename, str) or os.path.splitext(filename.lower())[1] not in {
            ".png",
            ".jpg",
            ".jpeg",
        }:
            raise ValueError("Choose a PNG or JPEG filename")
        if not isinstance(content, bytes) or not content or len(content) > max_bytes:
            raise ValueError("Image snapshot must be nonempty bytes and fit max_bytes")
        async with self._client._upload_http_client() as http_client:
            await self._client.org._check_upload_size(
                "character_image", len(content), timeout=timeout, http_client=http_client
            )
            data = await self._client._graphql(
                q.CREATE_IMAGE_FROM_IMAGE,
                {"file": None},
                upload=(os.path.basename(filename), content),
                path="create_image_from_image",
                submission_field="create_image_from_image",
                timeout=httpx.Timeout(360, connect=15) if timeout is None else timeout,
                http_client=http_client,
            )
        return _preview_receipt(data)

    def prepare_from_image_bytes_sync(
        self,
        filename: str,
        content: bytes,
        *,
        max_bytes: int = DEFAULT_IMAGE_SNAPSHOT_MAX_BYTES,
        timeout: float | httpx.Timeout | None = None,
    ) -> CharacterPreviewResult:
        """Prepare a selected image snapshot (sync)."""
        return asyncio.run(
            self.prepare_from_image_bytes(
                filename,
                content,
                max_bytes=max_bytes,
                timeout=timeout,
            )
        )

    async def generate_from_image(
        self,
        pending: CharacterPreviewResult,
        image_key: str,
        *,
        name: str | None = None,
        include_fingers: bool | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> CreateFromGeneratedImageResult:
        """Finalize a character from a previously generated preview (step 2 of the two-step flow).

        Omitted/None timeout uses 660-second HTTP phase limits, 15 seconds to connect;
        an explicit timeout overrides these limits.

        Use when create_from_prompt was called without on_previews_ready and returned a
        CharacterPreviewResult. Pick a key from pending.previews and pass it here.
        """
        return await self._finalize_from_image(
            pending.character_id,
            image_key,
            name=name,
            prompt=pending.prompt,
            include_fingers=include_fingers,
            timeout=httpx.Timeout(660, connect=15) if timeout is None else timeout,
        )

    def generate_from_image_sync(
        self,
        pending: CharacterPreviewResult,
        image_key: str,
        *,
        name: str | None = None,
        include_fingers: bool | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> CreateFromGeneratedImageResult:
        """Finalize a character from a previously generated preview (sync)."""
        return asyncio.run(
            self.generate_from_image(
                pending,
                image_key,
                name=name,
                include_fingers=include_fingers,
                timeout=timeout,
            )
        )

    async def list(self) -> list[Character]:
        """List all characters for the authenticated user."""
        return await self._client._graphql(
            q.LIST_CHARACTERS,
            path="characters",
            path_default=[],
            return_type=list[Character],
        )

    def list_sync(self) -> List[Character]:
        """List all characters for the authenticated user (sync)."""
        return asyncio.run(self.list())

    async def list_paged(
        self,
        *,
        query: str | None = None,
        source: AssetSource | None = None,
        order: AssetOrder | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> CharacterPage:
        """Search characters by name with server-side ordering and cursor pagination.

        Defaults: all sources, newest first, 20 items. ``mine`` means your organization;
        ``uthana`` means shared examples. Pass ``next_cursor`` with the same filters to
        continue; null ends the results. Requires the ``characters_paged`` API field.
        Existing ``list`` calls retain their behavior. Invalid options raise API errors.
        """
        variables = {
            "query": query,
            "source": source,
            "order": order,
            "limit": limit,
            "cursor": cursor,
        }
        return await self._client._graphql(
            q.LIST_CHARACTERS_PAGED,
            {key: value for key, value in variables.items() if value is not None},
            path="characters_paged",
            return_type=CharacterPage,
        )

    def list_paged_sync(
        self,
        *,
        query: str | None = None,
        source: AssetSource | None = None,
        order: AssetOrder | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> CharacterPage:
        """Search characters with server-side ordering and pagination (sync)."""
        return asyncio.run(
            self.list_paged(
                query=query,
                source=source,
                order=order,
                limit=limit,
                cursor=cursor,
            )
        )

    async def get(self, character_id: str) -> Character:
        """Get one live character by ID, including its owning ``org_id``.

        Raises a 404 ``UthanaError`` when no live character is returned. Deleted characters and
        characters outside the caller's access are not readable.
        """
        character = await self._client._graphql(
            q.GET_CHARACTER,
            {"character_id": character_id},
            path="character",
            return_type=Character,
        )
        if not character:
            raise UthanaError(404, f"No character found matching {character_id}", kind="http")
        return character

    def get_sync(self, character_id: str) -> Character:
        """Get one live character by ID (sync)."""
        return asyncio.run(self.get(character_id))

    async def download(
        self,
        character_id: str,
        *,
        output_format: OutputFormat = DEFAULT_OUTPUT_FORMAT,
        max_bytes: int | None = None,
    ) -> bytes:
        """Download a character model in the requested format, optionally size bounded."""
        ext = output_format.lower()
        url = (
            f"{self._client.base_url}/motion/bundle/{quote(character_id, safe='')}/character.{ext}"
        )
        return await self._client._request_bytes("GET", url, max_bytes=max_bytes)

    def download_sync(
        self,
        character_id: str,
        *,
        output_format: OutputFormat = DEFAULT_OUTPUT_FORMAT,
        max_bytes: int | None = None,
    ) -> bytes:
        """Download a character model in the requested format (sync)."""
        return asyncio.run(
            self.download(character_id, output_format=output_format, max_bytes=max_bytes)
        )

    async def rename(self, character_id: str, name: str) -> Character:
        """Rename a character by ID. Returns the updated record.

        The account's existing API write permissions apply.
        """
        return await self._update(character_id, {"name": name})

    def rename_sync(self, character_id: str, name: str) -> Character:
        """Rename a character by ID (sync)."""
        return asyncio.run(self.rename(character_id, name))

    async def delete(self, character_id: str) -> Character:
        """Soft-delete a character by ID. Returns the record with ``deleted`` set.

        Motions do not belong to a character and are kept. Use ``restore`` to undo.
        The account's existing API write permissions apply.
        """
        return await self._update(character_id, {"deleted": True})

    def delete_sync(self, character_id: str) -> Character:
        """Soft-delete a character by ID (sync)."""
        return asyncio.run(self.delete(character_id))

    async def restore(self, character_id: str) -> Character:
        """Restore a soft-deleted character by ID. Returns the record with ``deleted`` cleared.

        The account's existing API write permissions apply.
        """
        return await self._update(character_id, {"deleted": False})

    def restore_sync(self, character_id: str) -> Character:
        """Restore a soft-deleted character by ID (sync)."""
        return asyncio.run(self.restore(character_id))

    async def _update(self, character_id: str, changes: dict[str, object]) -> Character:
        """Send only the changed fields; an explicit null would clear the backend value."""
        return await self._client._graphql(
            q.UPDATE_CHARACTER,
            {"character_id": character_id, **changes},
            path="update_character.character",
            return_type=Character,
        )

    # ---------------------------------------------------------------------------
    # Private helpers
    # ---------------------------------------------------------------------------

    async def _finalize_from_image(
        self,
        character_id: str,
        image_key: str,
        name: str | None = None,
        prompt: str = "",
        *,
        include_fingers: bool | None = None,
        timeout: float | httpx.Timeout | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> CreateFromGeneratedImageResult:
        """CREATE_CHARACTER_FROM_IMAGE — shared finalization step."""
        variables: dict = {
            "character_id": character_id,
            "image_key": image_key,
            "prompt": prompt,
            "name": name,
        }
        if include_fingers is not None:
            variables["include_fingers"] = include_fingers
        data = await self._client._graphql(
            q.CREATE_CHARACTER_FROM_IMAGE,
            variables,
            path="create_character_from_image",
            submission_field="create_character_from_image",
            timeout=timeout,
            http_client=http_client,
        )
        return CreateFromGeneratedImageResult(
            character=submitted_record(data, "character"),
            auto_rig_confidence=data.get("auto_rig_confidence"),
        )
