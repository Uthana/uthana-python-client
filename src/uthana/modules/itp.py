"""Generate a saved static pose from a single image."""

from __future__ import annotations

import asyncio
from pathlib import Path

from ..graphql import q
from ..pose_image import MAX_POSE_IMAGE_BYTES, validate_pose_image_async
from ..types import Job, UthanaError
from ._base import _BaseModule, paid_submission

MAX_MOTION_NAME_CHARACTERS = 200


class ItpModule(_BaseModule):
    async def create(
        self,
        file_path: str | Path,
        *,
        motion_name: str | None = None,
        character_id: str | None = None,
        request_id: str | None = None,
    ) -> Job:
        """Save the body and hand pose in a photo as a single frame of 3D motion.

        Submit a PNG, JPEG or WebP. Poll jobs.get with the returned job ID.
        """
        path = Path(file_path)
        with path.open("rb") as source:
            content = source.read(MAX_POSE_IMAGE_BYTES + 1)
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
        await validate_pose_image_async(content)
        path = Path(filename)
        if motion_name is None:
            stem = path.stem
            motion_name = (
                stem if stem.strip() and len(stem) <= MAX_MOTION_NAME_CHARACTERS else "pose"
            )
        with paid_submission("create_image_to_pose"):
            job = await self._client._graphql(
                q.CREATE_IMAGE_TO_POSE,
                {
                    "file": None,
                    "motion_name": motion_name,
                    "character_id": character_id,
                    "request_id": request_id,
                },
                upload=(path.name, content),
                path="create_image_to_pose.job",
                return_type=Job,
            )
        job_id = job.get("id") if isinstance(job, dict) else None
        if not isinstance(job_id, str) or not job_id.strip():
            raise UthanaError(
                502,
                "Pose submission returned no valid job ID. "
                "Check existing pose jobs before resubmitting.",
                kind="uncertain",
            )
        return job
