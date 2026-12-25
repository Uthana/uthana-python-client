"""Generate a saved static pose from a single image."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from ..graphql import q
from ..pose_image import MAX_POSE_IMAGE_BYTES, validate_pose_image_async
from ..types import Job, UthanaError
from ._base import _BaseModule

MAX_MOTION_NAME_CHARACTERS = 200


def _has_unconfirmed_result(error: UthanaError) -> bool:
    if error.kind == "http":
        return error.status_code >= 500
    if error.kind != "graphql" or error.response_data is None:
        return False
    has_execution_data = "data" in error.response_data
    data = error.response_data.get("data")
    has_mutation_data = isinstance(data, dict) and data.get("create_image_to_pose") is not None
    errors = error.response_data.get("errors")
    if not isinstance(errors, list):
        return has_execution_data
    for item in errors:
        if not isinstance(item, dict):
            if has_execution_data:
                return True
            continue
        path = item.get("path")
        is_pose_error = isinstance(path, list) and bool(path) and path[0] == "create_image_to_pose"
        is_rejection = (
            not has_mutation_data
            and path == ["create_image_to_pose"]
            and item.get("type") == "PoseImageError"
        )
        if (has_execution_data or is_pose_error) and not is_rejection:
            return True
    return False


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
        try:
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
        except (httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError):
            raise
        except (httpx.TransportError, httpx.DecodingError, UthanaError) as error:
            if isinstance(error, UthanaError) and not _has_unconfirmed_result(error):
                raise
            status_code = (
                error.status_code
                if isinstance(error, UthanaError) and error.kind == "http"
                else 502
            )
            raise UthanaError(
                status_code,
                "Pose submission was not confirmed. Check existing pose jobs before resubmitting.",
                kind="uncertain",
            ) from error
        job_id = job.get("id") if isinstance(job, dict) else None
        if not isinstance(job_id, str) or not job_id.strip():
            raise UthanaError(
                502,
                "Pose submission returned no valid job ID. "
                "Check existing pose jobs before resubmitting.",
                kind="uncertain",
            )
        return job
