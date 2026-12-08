"""Generate a saved static pose from a single image."""

from __future__ import annotations

import asyncio
from pathlib import Path

from ..graphql import q
from ..types import Job
from ._base import _BaseModule

MAX_IMAGE_BYTES = 20 * 1024 * 1024


class ItpModule(_BaseModule):
    async def create(
        self,
        file_path: str | Path,
        *,
        motion_name: str | None = None,
        character_id: str | None = None,
        request_id: str | None = None,
    ) -> Job:
        """Submit a PNG, JPEG or WebP. Poll jobs.get with the returned ID."""
        path = Path(file_path)
        with path.open("rb") as source:
            content = source.read(MAX_IMAGE_BYTES + 1)
        return await self.create_from_bytes(
            path.name,
            content=content,
            motion_name=motion_name,
            character_id=character_id,
            request_id=request_id,
        )

    def create_sync(
        self,
        file_path: str | Path,
        *,
        motion_name: str | None = None,
        character_id: str | None = None,
        request_id: str | None = None,
    ) -> Job:
        return asyncio.run(
            self.create(
                file_path, motion_name=motion_name, character_id=character_id, request_id=request_id
            )
        )

    async def create_from_bytes(
        self,
        filename: str,
        *,
        content: bytes,
        motion_name: str | None = None,
        character_id: str | None = None,
        request_id: str | None = None,
    ) -> Job:
        """Submit a bounded in-memory image snapshot."""
        if not isinstance(content, bytes):
            raise ValueError("Pass the pose image content as bytes.")
        if not content or len(content) > MAX_IMAGE_BYTES:
            raise ValueError("Choose a nonempty pose image of at most 20 MiB.")
        return await self._client._graphql(
            q.CREATE_IMAGE_TO_POSE,
            {
                "file": None,
                "motion_name": Path(filename).stem if motion_name is None else motion_name,
                "character_id": character_id,
                "request_id": request_id,
            },
            upload=(Path(filename).name, content),
            path="create_image_to_pose.job",
            return_type=Job,
        )
