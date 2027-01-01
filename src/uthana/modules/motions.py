# (c) Copyright 2026 Uthana, Inc. All Rights Reserved

"""Motion management: list, download, share, delete, rename, favorite, bake, locomotion."""

from __future__ import annotations

import asyncio
import math
from typing import List, Literal, cast
from urllib.parse import quote

import httpx

from ..graphql import q
from ..stitch import (
    StitchInput,
    StitchParams,
    StitchResult,
    validate_stitch_input,
    validate_stitch_params,
)
from ..types import (
    DEFAULT_OUTPUT_FORMAT,
    AssetOrder,
    AssetSource,
    Job,
    Motion,
    MotionDownloadRecord,
    MotionPage,
    MotionRatingValue,
    OutputFormat,
    RobotFormat,
    ShareLink,
    TextToMotionResult,
    UthanaCharacters,
    UthanaError,
)
from ._base import _BaseModule, paid_submission

# The backend waits up to 600 seconds for the GPU robot retarget job before it responds.
ROBOT_DOWNLOAD_TIMEOUT = httpx.Timeout(660.0, connect=15.0)
ROBOT_DOWNLOAD_FPS = (24, 30, 60)

# Social preview image rendered for a share link: the smallest Open Graph image size that
# X accepts (LinkedIn recommends the same 1.91:1 ratio). The Uthana web app uses these values.
SHARE_IMAGE_FPS = 10
SHARE_IMAGE_WIDTH_PX = 300
SHARE_IMAGE_HEIGHT_PX = 157
SHARE_FULL_WINDOW = (0.0, 1.0)


def _validate_share_window(start: float, end: float) -> None:
    """Reject a playback window unless it is a finite fraction range 0 <= start < end <= 1."""
    is_boolean = isinstance(start, bool) or isinstance(end, bool)
    is_numeric = isinstance(start, (int, float)) and isinstance(end, (int, float))
    if is_boolean or not is_numeric:
        raise ValueError("Share window fractions must be numbers satisfying 0 <= start < end <= 1")
    has_finite_values = math.isfinite(start) and math.isfinite(end)
    if not has_finite_values or not 0 <= start < end <= 1:
        raise ValueError("Share window fractions must be finite and satisfy 0 <= start < end <= 1")


class MotionsModule(_BaseModule):
    """Motion management: list, download, share, delete, rename, favorite, bake, locomotion."""

    async def list(self) -> list[Motion]:
        """List all motions for the authenticated user."""
        return await self._client._graphql(
            q.LIST_MOTIONS,
            path="motions",
            path_default=[],
            return_type=list[Motion],
        )

    def list_sync(self) -> List[Motion]:
        """List all motions for the authenticated user (sync)."""
        return asyncio.run(self.list())

    async def list_paged(
        self,
        *,
        query: str | None = None,
        source: AssetSource | None = None,
        order: AssetOrder | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        method: str | None = None,
    ) -> MotionPage:
        """Search motions by name with server-side ordering and cursor pagination.

        Defaults: all sources, newest first, 20 items. ``mine`` means your organization;
        ``uthana`` means shared examples. Pass ``next_cursor`` with the same filters to
        continue; null ends the results. Requires the ``motions_paged`` API field.
        Existing ``list`` calls retain their behavior. Invalid options raise API errors.
        """
        variables = {
            "query": query,
            "source": source,
            "order": order,
            "limit": limit,
            "cursor": cursor,
            "method": method,
        }
        return await self._client._graphql(
            q.LIST_MOTIONS_PAGED,
            {key: value for key, value in variables.items() if value is not None},
            path="motions_paged",
            return_type=MotionPage,
        )

    def list_paged_sync(
        self,
        *,
        query: str | None = None,
        source: AssetSource | None = None,
        order: AssetOrder | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        method: str | None = None,
    ) -> MotionPage:
        """Search motions with server-side ordering and pagination (sync)."""
        return asyncio.run(
            self.list_paged(
                query=query,
                source=source,
                order=order,
                limit=limit,
                cursor=cursor,
                method=method,
            )
        )

    async def get(self, motion_id: str) -> Motion:
        """Get a motion and its asset metadata, including native bundle information."""
        motion = await self._client._graphql(
            q.GET_MOTION,
            {"motion_id": motion_id},
            path="motion",
            return_type=Motion,
        )
        if not motion:
            raise UthanaError(404, "Motion not found", kind="http")
        return motion

    def get_sync(self, motion_id: str) -> Motion:
        """Get a motion and its asset metadata (sync)."""
        return asyncio.run(self.get(motion_id))

    async def catalog(self) -> dict:
        """List motion-viewer motions with tags and their owning organization IDs.

        Includes the authenticated organization ID to distinguish its motions from
        library motions. The simpler :meth:`list` interface remains unchanged.
        """
        return await self._client._graphql(q.MOTION_CATALOG)

    def catalog_sync(self) -> dict:
        """Get the motion-viewer catalog and authenticated organization ID (sync)."""
        return asyncio.run(self.catalog())

    async def create_edit_job(
        self,
        motion_id: str,
        prompt: str,
        *,
        character_id: str | None = None,
    ) -> Job:
        """Submit a paid edit and keep the job ID to check progress."""
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 2000 or "\x00" in prompt:
            raise ValueError("Enter an edit of 1 to 2000 characters without NUL")
        with paid_submission("create_motion_edit_job"):
            submission = await self._client._graphql(
                q.CREATE_MOTION_EDIT_JOB,
                {
                    "motion_id": motion_id,
                    "prompt": prompt.strip(),
                    "character_id": character_id,
                },
                path="create_motion_edit_job",
            )
        job = submission.get("job") if isinstance(submission, dict) else None
        if not isinstance(job, dict):
            job = {}
        job_id = job.get("id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise UthanaError(502, "Edit submission could not be confirmed", kind="uncertain")
        status = job.get("status")
        if not isinstance(status, str) or not status.strip():
            raise UthanaError(
                502,
                "Edit status was missing. Poll the returned job ID before resubmitting.",
                kind="uncertain",
                response_data={"job_id": job_id},
            )
        return Job(id=job_id, status=status)

    def create_edit_job_sync(
        self,
        motion_id: str,
        prompt: str,
        *,
        character_id: str | None = None,
    ) -> Job:
        """Submit an edit and return the job for jobs.wait_sync()."""
        return asyncio.run(self.create_edit_job(motion_id, prompt, character_id=character_id))

    async def trim(self, motion_id: str, start: float, end: float, name: str) -> Motion:
        """Create a trimmed motion from normalized start/end fractions without looping.

        Fractions address the source duration, with ``0 <= start < end <= 1``.
        Convert time values to fractions using the source motion's native duration.
        """
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, (int, float))
            or not isinstance(end, (int, float))
            or not math.isfinite(start)
            or not math.isfinite(end)
            or not 0 <= start < end <= 1
        ):
            raise ValueError("Trim fractions must be finite and satisfy 0 <= start < end <= 1")
        return await self._client._graphql(
            q.TRIM_MOTION,
            {"motion_id": motion_id, "start": start, "end": end, "name": name},
            path="trim_and_loop_motion.motion",
            return_type=Motion,
        )

    def trim_sync(self, motion_id: str, start: float, end: float, name: str) -> Motion:
        """Create a trimmed motion without enabling looping (sync)."""
        return asyncio.run(self.trim(motion_id, start, end, name))

    async def mirror(
        self,
        motion_id: str,
        name: str | None = None,
        *,
        timeout: float | httpx.Timeout | None = None,
    ) -> Motion:
        """Create a left-to-right mirrored copy of a motion as a new motion.

        Left and right swap, so a right-handed action becomes left-handed. The source is kept,
        and the copy has the same length. Omit ``name`` to use the source name followed by
        ``(mirrored)``. Charged per second of output. Omitted/``None`` timeout uses
        360-second HTTP phase limits with a 15-second connect limit. No retries.
        """
        if not isinstance(motion_id, str) or not motion_id.strip():
            raise ValueError("motion_id must be a non-empty string")
        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise ValueError("name must be a non-empty string when provided")
        with paid_submission("mirror_motion"):
            motion = await self._client._graphql(
                q.MIRROR_MOTION,
                {"motion_id": motion_id, "motion_name": name},
                path="mirror_motion.motion",
                return_type=Motion,
                timeout=httpx.Timeout(360, connect=15) if timeout is None else timeout,
            )
        if (
            not isinstance(motion, dict)
            or not isinstance(motion.get("id"), str)
            or not motion["id"].strip()
        ):
            raise UthanaError(
                502,
                "The operation returned no motion ID and may have succeeded. "
                "Inspect existing work before resubmitting.",
                kind="uncertain",
            )
        return motion

    def mirror_sync(
        self,
        motion_id: str,
        name: str | None = None,
        *,
        timeout: float | httpx.Timeout | None = None,
    ) -> Motion:
        """Create a left-to-right mirrored copy of a motion (sync)."""
        return asyncio.run(self.mirror(motion_id, name, timeout=timeout))

    async def stitch(
        self,
        options: StitchInput,
        *,
        timeout: float | httpx.Timeout | None = 360,
    ) -> StitchResult:
        """Stitch two flat motion steps with server sampling and alignment.

        Ranges use native frames or seconds. Omitted placement continues travel;
        outgoing placement fields use relative meters and rightward degrees. No retries.
        Requires server support for stitch(input: StitchInput!).
        """
        result = await self._client._graphql(
            q.STITCH,
            {"input": validate_stitch_input(options)},
            path="stitch",
            timeout=timeout,
        )
        motion = result.get("motion") if isinstance(result, dict) else None
        resolved_steps = result.get("resolved_steps") if isinstance(result, dict) else None
        is_valid_motion = (
            isinstance(motion, dict)
            and isinstance(motion_id := motion.get("id"), str)
            and bool(motion_id.strip())
        )
        has_valid_resolved_steps = isinstance(resolved_steps, list) and len(resolved_steps) == 2
        if not is_valid_motion:
            raise UthanaError(
                200,
                "Stitch returned an invalid motion: expected a motion object with a nonempty id",
                kind="uncertain",
            )
        if not has_valid_resolved_steps:
            raise UthanaError(
                200,
                "Stitch result must include exactly two resolved steps",
                kind="uncertain",
            )
        return cast(StitchResult, result)

    def stitch_sync(
        self, options: StitchInput, *, timeout: float | httpx.Timeout | None = 360
    ) -> StitchResult:
        """Server-prepared stitching (sync)."""
        return asyncio.run(self.stitch(options, timeout=timeout))

    async def create_stitched_motion(
        self,
        character_id: str,
        prefix: StitchParams,
        suffix: StitchParams,
        *,
        timeout: float | httpx.Timeout | None = None,
    ) -> Motion:
        """Join two sampled clips through the enhanced stitch preview API.

        The caller supplies world-space root/pelvis samples on the same character
        at zero, lower trim, and upper trim. Positions use meters in Y-up space,
        rotations use x/y/z/w quaternions, and yaw uses radians. No placeholder
        poses, sampling, spatial alignment, or retries are supplied by the client.
        This synchronous API operation creates a new motion and may be charged.
        Omitted/None timeout uses 360-second HTTP phase limits, 15 seconds to connect;
        an explicit timeout overrides these limits. A missing motion ID is uncertain.
        """
        if not isinstance(character_id, str) or not character_id.strip():
            raise ValueError("character_id is required")
        motion = await self._client._graphql(
            q.CREATE_ENHANCED_STITCHED_MOTION,
            {
                "stitch_input": {
                    "character_id": character_id,
                    "prefix": validate_stitch_params(prefix),
                    "suffix": validate_stitch_params(suffix),
                }
            },
            path="create_enhanced_stitched_motion.motion",
            return_type=Motion,
            timeout=httpx.Timeout(360, connect=15) if timeout is None else timeout,
        )
        if (
            not isinstance(motion, dict)
            or not isinstance(motion.get("id"), str)
            or not motion["id"].strip()
        ):
            raise UthanaError(
                502,
                "The operation returned no motion ID and may have succeeded. "
                "Inspect existing work before resubmitting.",
                kind="uncertain",
            )
        return motion

    def create_stitched_motion_sync(
        self,
        character_id: str,
        prefix: StitchParams,
        suffix: StitchParams,
        *,
        timeout: float | httpx.Timeout | None = None,
    ) -> Motion:
        """Join two sampled motion clips through the preview API (sync)."""
        return asyncio.run(
            self.create_stitched_motion(character_id, prefix, suffix, timeout=timeout)
        )

    async def create_looped_motion(
        self,
        character_id: str,
        motion_id: str,
        *,
        trim_start_pct: float = 0.0,
        trim_end_pct: float = 1.0,
        zone_duration: float = 2.0,
        loop_mode: Literal["closed", "open"] = "closed",
        zone_mode: Literal["modify", "extend"] = "modify",
        zone_end_position: dict[str, float] | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> Motion:
        """Create a new looped motion through the simplified preview API.

        Trims are normalized fractions. Closed loops return to their start;
        open loops continue traveling. Modify replaces an existing interval,
        while extend adds a transition. The optional open-loop target uses the
        API's planar x/y coordinates and facing_angle in radians. Without a
        target, the API estimates continued travel. This synchronous operation
        can be charged and is never retried by the client.
        Omitted/None timeout uses 360-second HTTP phase limits, 15 seconds to connect;
        an explicit timeout overrides these limits. A missing motion ID is uncertain.
        """

        def finite(value):
            return (
                not isinstance(value, bool)
                and isinstance(value, (int, float))
                and math.isfinite(value)
            )

        if not all(isinstance(v, str) and v.strip() for v in (character_id, motion_id)):
            raise ValueError("character_id and motion_id are required")
        if not all(finite(v) for v in (trim_start_pct, trim_end_pct, zone_duration)):
            raise ValueError("Trim fractions and zone_duration must be finite numbers")
        if not 0 <= trim_start_pct < trim_end_pct <= 1 or zone_duration <= 0:
            raise ValueError(
                "Require 0 <= trim_start_pct < trim_end_pct <= 1 and zone_duration > 0"
            )
        if loop_mode not in {"closed", "open"} or zone_mode not in {"modify", "extend"}:
            raise ValueError("Invalid loop_mode or zone_mode")
        if zone_end_position is not None:
            if (
                loop_mode != "open"
                or not isinstance(zone_end_position, dict)
                or not {"x", "y"} <= zone_end_position.keys() <= {"x", "y", "facing_angle"}
                or not all(finite(v) for v in zone_end_position.values())
            ):
                raise ValueError(
                    "An open-loop target requires finite x/y and optional facing_angle"
                )
        motion = await self._client._graphql(
            q.CREATE_LOOPED_MOTION,
            {
                "character_id": character_id,
                "motion_id": motion_id,
                "trim_start_pct": trim_start_pct,
                "trim_end_pct": trim_end_pct,
                "zone_duration": zone_duration,
                "loop_mode": loop_mode,
                "zone_mode": zone_mode,
                "zone_end_position": zone_end_position,
            },
            path="create_looped_motion.motion",
            return_type=Motion,
            timeout=httpx.Timeout(360, connect=15) if timeout is None else timeout,
        )
        if (
            not isinstance(motion, dict)
            or not isinstance(motion.get("id"), str)
            or not motion["id"].strip()
        ):
            raise UthanaError(
                502,
                "The operation returned no motion ID and may have succeeded. "
                "Inspect existing work before resubmitting.",
                kind="uncertain",
            )
        return motion

    def create_looped_motion_sync(
        self,
        character_id: str,
        motion_id: str,
        *,
        trim_start_pct: float = 0.0,
        trim_end_pct: float = 1.0,
        zone_duration: float = 2.0,
        loop_mode: Literal["closed", "open"] = "closed",
        zone_mode: Literal["modify", "extend"] = "modify",
        zone_end_position: dict[str, float] | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> Motion:
        """Create a loop through the simplified preview API (sync)."""
        return asyncio.run(
            self.create_looped_motion(
                character_id,
                motion_id,
                trim_start_pct=trim_start_pct,
                trim_end_pct=trim_end_pct,
                zone_duration=zone_duration,
                loop_mode=loop_mode,
                zone_mode=zone_mode,
                zone_end_position=zone_end_position,
                timeout=timeout,
            )
        )

    async def download_allowed(self, motion_id: str, character_id: str) -> dict:
        """Check download eligibility for a motion/character pair without downloading."""
        return await self._client._graphql(
            q.DOWNLOAD_ALLOWED,
            {"motion_id": motion_id, "character_id": character_id},
            path="motion_download_allowed",
        )

    def download_allowed_sync(self, motion_id: str, character_id: str) -> dict:
        """Check download eligibility for a motion/character pair (sync)."""
        return asyncio.run(self.download_allowed(motion_id, character_id))

    async def download(
        self,
        character_id: str,
        motion_id: str,
        *,
        output_format: OutputFormat = DEFAULT_OUTPUT_FORMAT,
        fps: int | None = None,
        no_mesh: bool | None = None,
        in_place: bool | None = None,
        roblox_compatible: bool | None = None,
        speed_multiplier: float | None = None,
        torso_only: bool | None = None,
        max_bytes: int | None = None,
    ) -> bytes:
        """Download a GLB, FBX, or BVH animation retargeted to the given character.

        Optional export parameters retain backend defaults when omitted. ``no_mesh``
        controls mesh inclusion; skeleton and animation remain in supported formats.
        ``max_bytes`` bounds the downloaded response when supplied.
        """
        url = self._client._motion_url(
            character_id=character_id,
            motion_id=motion_id,
            output_format=output_format,
            fps=fps,
            no_mesh=no_mesh,
            in_place=in_place,
            roblox_compatible=roblox_compatible,
            speed_multiplier=speed_multiplier,
            torso_only=torso_only,
        )
        return await self._client._request_bytes("GET", url, max_bytes=max_bytes)

    def download_sync(
        self,
        character_id: str,
        motion_id: str,
        *,
        output_format: OutputFormat = DEFAULT_OUTPUT_FORMAT,
        fps: int | None = None,
        no_mesh: bool | None = None,
        in_place: bool | None = None,
        roblox_compatible: bool | None = None,
        speed_multiplier: float | None = None,
        torso_only: bool | None = None,
        max_bytes: int | None = None,
    ) -> bytes:
        """Download a motion animation retargeted to the given character (sync)."""
        return asyncio.run(
            self.download(
                character_id,
                motion_id,
                output_format=output_format,
                fps=fps,
                no_mesh=no_mesh,
                in_place=in_place,
                roblox_compatible=roblox_compatible,
                speed_multiplier=speed_multiplier,
                torso_only=torso_only,
                max_bytes=max_bytes,
            )
        )

    async def download_robot(
        self,
        character_id: str,
        motion_id: str,
        *,
        robot: RobotFormat = "unitree_g1",
        fps: int | None = None,
        max_bytes: int | None = None,
        timeout: float | httpx.Timeout = ROBOT_DOWNLOAD_TIMEOUT,
    ) -> bytes:
        """Download a motion retargeted to a robot as CSV joint trajectories.

        ``unitree_g1`` is the only supported robot. The character ID selects access and
        download billing only; the output is always for the robot. ``fps`` is 24, 30, or 60
        and the backend uses 30 when omitted. The robot retarget runs on a GPU, so the
        default HTTP read timeout allows 660 seconds.
        """
        if robot != "unitree_g1":
            raise ValueError("Robot must be unitree_g1")
        has_supported_fps = fps is None or (type(fps) is int and fps in ROBOT_DOWNLOAD_FPS)
        if not has_supported_fps:
            raise ValueError("Robot download fps must be 24, 30, or 60")
        character = quote(character_id, safe="")
        motion = quote(motion_id, safe="")
        url = (
            f"{self._client.base_url}/motion/file/motion_viewer/{character}/{motion}/csv/"
            f"{robot}_{character}-{motion}.csv"
        )
        if fps is not None:
            url += f"?fps={fps}"
        return await self._client._request_bytes("GET", url, max_bytes=max_bytes, timeout=timeout)

    def download_robot_sync(
        self,
        character_id: str,
        motion_id: str,
        *,
        robot: RobotFormat = "unitree_g1",
        fps: int | None = None,
        max_bytes: int | None = None,
        timeout: float | httpx.Timeout = ROBOT_DOWNLOAD_TIMEOUT,
    ) -> bytes:
        """Download a motion retargeted to a robot as CSV joint trajectories (sync)."""
        return asyncio.run(
            self.download_robot(
                character_id,
                motion_id,
                robot=robot,
                fps=fps,
                max_bytes=max_bytes,
                timeout=timeout,
            )
        )

    async def preview(
        self,
        character_id: str,
        motion_id: str,
        *,
        format: Literal["webm", "apng"] = "webm",
        max_bytes: int | None = None,
        timeout: float | httpx.Timeout = 60.0,
    ) -> bytes:
        """Download a WebM or APNG preview without charging download seconds.

        WebM and a 60-second request timeout remain the defaults. APNG uses the
        existing ``preview.png`` endpoint. Export effects do not apply to previews.
        """
        if format not in ("webm", "apng"):
            raise ValueError("Preview format must be webm or apng")
        suffix = "png" if format == "apng" else "webm"
        character = quote(character_id, safe="")
        motion = quote(motion_id, safe="")
        url = f"{self._client.base_url}/app/preview/{character}/{motion}/preview.{suffix}"
        return await self._client._request_bytes("GET", url, max_bytes=max_bytes, timeout=timeout)

    def preview_sync(
        self,
        character_id: str,
        motion_id: str,
        *,
        format: Literal["webm", "apng"] = "webm",
        max_bytes: int | None = None,
        timeout: float | httpx.Timeout = 60.0,
    ) -> bytes:
        """Download a WebM or APNG motion preview (sync)."""
        return asyncio.run(
            self.preview(
                character_id, motion_id, format=format, max_bytes=max_bytes, timeout=timeout
            )
        )

    async def share(
        self,
        character_id: str,
        motion_id: str,
        *,
        start: float = 0.0,
        end: float = 1.0,
        timeout: float | httpx.Timeout | None = None,
    ) -> ShareLink:
        """Create a public link that opens this motion on this character in the Uthana viewer.

        Anyone with ``preview_url`` can open the 3D viewer without an account, and the
        link stays public. The owner already sees the motion while logged in and does not
        need it; use it to show a result to someone outside the organization or to
        Uthana support. ``start`` and ``end`` are normalized fractions of the source
        duration (``0 <= start < end <= 1``) that narrow the viewer's playback window;
        the motion itself is unchanged. The backend also renders a small social preview
        image, returned as ``png_url``. Creating the same link again is harmless.
        """
        _validate_share_window(start, end)
        data = await self._client._graphql(
            q.CREATE_SHARE_LINK,
            {
                "character_id": character_id,
                "motion_id": motion_id,
                "start": start,
                "end": end,
                "fps": SHARE_IMAGE_FPS,
                "wd": SHARE_IMAGE_WIDTH_PX,
                "ht": SHARE_IMAGE_HEIGHT_PX,
            },
            path="create_share_link",
            timeout=timeout,
        )
        png_url = data.get("png_url") if isinstance(data, dict) else None
        if not isinstance(png_url, str) or not png_url.strip():
            raise UthanaError(
                502,
                "create_share_link returned no preview image URL, so the link may not be "
                "public. Open the motion in the Uthana app and use Share before sending it.",
                kind="uncertain",
            )
        character = quote(character_id, safe="")
        motion = quote(motion_id, safe="")
        preview_url = f"{self._client.base_url}/app/preview/{character}/{motion}"
        if (start, end) != SHARE_FULL_WINDOW:
            preview_url += f"?start={start}&end={end}"
        return ShareLink(
            character_id=character_id,
            motion_id=motion_id,
            start=start,
            end=end,
            preview_url=preview_url,
            png_url=png_url,
        )

    def share_sync(
        self,
        character_id: str,
        motion_id: str,
        *,
        start: float = 0.0,
        end: float = 1.0,
        timeout: float | httpx.Timeout | None = None,
    ) -> ShareLink:
        """Create a public viewer link for a motion on a character (sync)."""
        return asyncio.run(
            self.share(character_id, motion_id, start=start, end=end, timeout=timeout)
        )

    async def delete(self, motion_id: str) -> Motion:
        """Soft-delete a motion by ID. Returns the record with ``deleted`` set.

        Use ``restore`` to undo.
        The account's existing API write permissions apply.
        """
        return await self._update(motion_id, {"deleted": True})

    def delete_sync(self, motion_id: str) -> Motion:
        """Soft-delete a motion by ID (sync)."""
        return asyncio.run(self.delete(motion_id))

    async def restore(self, motion_id: str) -> Motion:
        """Restore a soft-deleted motion by ID. Returns the record with ``deleted`` cleared.

        The account's existing API write permissions apply.
        """
        return await self._update(motion_id, {"deleted": False})

    def restore_sync(self, motion_id: str) -> Motion:
        """Restore a soft-deleted motion by ID (sync)."""
        return asyncio.run(self.restore(motion_id))

    async def rename(self, motion_id: str, new_name: str) -> Motion:
        """Rename a motion by ID. Returns the updated record.

        The account's existing API write permissions apply.
        """
        return await self._update(motion_id, {"name": new_name})

    def rename_sync(self, motion_id: str, new_name: str) -> Motion:
        """Rename a motion by ID (sync)."""
        return asyncio.run(self.rename(motion_id, new_name))

    async def _update(self, motion_id: str, changes: dict[str, object]) -> Motion:
        """Send only the changed fields; an explicit null would clear the backend value."""
        return await self._client._graphql(
            q.UPDATE_MOTION,
            {"motion_id": motion_id, **changes},
            path="update_motion.motion",
            return_type=Motion,
        )

    async def list_downloads(self) -> List[MotionDownloadRecord]:
        """List the authenticated user's motion download history. This is a free read.

        These records track download seconds, not generation costs. Use the PAYG
        ledger for actual charges; this API does not support pagination or filters.
        """
        return await self._client._graphql(
            q.GET_MOTION_DOWNLOADS,
            path="motion_downloads",
            path_default=[],
            return_type=list[MotionDownloadRecord],
        )

    def list_downloads_sync(self) -> List[MotionDownloadRecord]:
        """List motion download history (sync)."""
        return asyncio.run(self.list_downloads())

    async def rate(
        self,
        motion_id: str,
        score: MotionRatingValue | Literal[0, 1],
        *,
        label_id: str | None = None,
    ) -> None:
        """Save "like" or "dislike", or pass None to clear your vote.

        Clearing applies to the whole motion; omit label_id when clearing.
        """
        if score is None:
            if label_id is not None:
                raise ValueError("Clearing a rating applies to the whole motion; omit label_id")
            result: object = await self._client._graphql(
                q.CLEAR_MOTION_RATING, {"motion_id": motion_id}, path="clear_motion_rating"
            )
            if not isinstance(result, dict) or result.get("ok") is not True:
                raise UthanaError(
                    502,
                    "Clearing the rating returned no confirmation. Inspect the motion's "
                    "current rating before trying again.",
                    kind="uncertain",
                )
            return
        numeric_score = {"like": 1, "dislike": 0}.get(score) if isinstance(score, str) else score
        if type(numeric_score) is not int or numeric_score not in (0, 1):
            raise ValueError(
                "Motion rating score must be 'like', 'dislike', or None to clear your vote"
            )
        await self._client._graphql(
            q.RATE_MOTION, {"motion_id": motion_id, "score": numeric_score, "label_id": label_id}
        )

    def rate_sync(
        self,
        motion_id: str,
        score: MotionRatingValue | Literal[0, 1],
        *,
        label_id: str | None = None,
    ) -> None:
        """Save "like" or "dislike", or pass None to clear your vote (sync)."""
        return asyncio.run(self.rate(motion_id, score, label_id=label_id))

    async def favorite(self, motion_id: str, favorite: bool = True) -> None:
        """Add the motion to your favorites. Repeating the call keeps it favorited.

        The existing favorite(id, False) form remains supported for removal.
        """
        if type(favorite) is not bool:
            raise ValueError("Favorite state must be True or False")
        result: object = await self._client._graphql(
            q.FAVORITE_MOTION,
            {"motion_id": motion_id, "favorite": favorite},
            path="favorite_motion",
        )
        if not isinstance(result, dict) or result.get("__typename") != "FavoriteMotion":
            raise UthanaError(
                502,
                "Changing the favorite returned no confirmation. "
                "Check your favorites before trying again.",
                kind="uncertain",
            )

    def favorite_sync(self, motion_id: str, favorite: bool = True) -> None:
        """Add a favorite (sync); passing False removes it for compatibility."""
        asyncio.run(self.favorite(motion_id, favorite))

    async def unfavorite(self, motion_id: str) -> None:
        """Remove the motion from your favorites; repeating the call is harmless."""
        await self.favorite(motion_id, False)

    def unfavorite_sync(self, motion_id: str) -> None:
        """Remove the motion from your favorites (sync)."""
        asyncio.run(self.unfavorite(motion_id))

    async def bake_with_changes(
        self,
        gltf_content: str,
        motion_name: str,
        *,
        character_id: str | None = None,
        source_motion_id: str | None = None,
    ) -> TextToMotionResult:
        """Bake GLTF content as a new motion for an existing character.

        Use this to submit custom or edited GLTF animation data to the platform.
        Returns the resulting motion_id and character_id. ``source_motion_id``
        optionally associates the baked motion with its source animation.
        """
        char_id = character_id or UthanaCharacters.tar
        variables = {
            "gltf": gltf_content,
            "motionName": motion_name,
            "characterId": char_id,
        }
        if source_motion_id is not None:
            variables["sourceMotionId"] = source_motion_id
        data = await self._client._graphql(
            q.CREATE_MOTION_FROM_GLTF, variables, path="create_motion_from_gltf"
        )
        data = data or {}
        motion = data.get("motion") or {}
        motion_id = motion.get("id")
        if not motion_id:
            raise UthanaError(400, "create_motion_from_gltf did not return motion id")
        return TextToMotionResult(character_id=char_id, motion_id=motion_id)

    def bake_with_changes_sync(
        self,
        gltf_content: str,
        motion_name: str,
        *,
        character_id: str | None = None,
        source_motion_id: str | None = None,
    ) -> TextToMotionResult:
        """Bake GLTF content as a new motion for an existing character (sync)."""
        return asyncio.run(
            self.bake_with_changes(
                gltf_content,
                motion_name,
                character_id=character_id,
                source_motion_id=source_motion_id,
            )
        )

    async def create_locomotion(
        self,
        character_id: str,
        *,
        strides: int | None = None,
        move_speed: float | None = None,
        style_id: str | None = None,
        travel_angle: float | None = None,
    ) -> TextToMotionResult:
        """Generate controllable locomotion for a character.

        See `https://uthana.com/docs/api/capabilities/locomotion` for full details.

        Optional parameters use API defaults when omitted:

        - **strides**: number of full stride pairs (1–5; default 4).
        - **move_speed**: speed in m/s (0.25–8.0; default 1.2; recommended up to 6.0).
        - **style_id**: from :meth:`list_locomotion_styles` (default ``neutral_male_a``).
        - **travel_angle**: direction in degrees on the ground plane, -180 to 180
          (0 forward, 90 to the character’s left, -90 to its right; default 0.0).

        Returns ``character_id`` and ``motion_id`` like text-to-motion.
        """
        variables: dict[str, object] = {"character_id": character_id}
        if strides is not None:
            variables["strides"] = strides
        if move_speed is not None:
            variables["move_speed"] = move_speed
        if style_id is not None:
            variables["style_id"] = style_id
        if travel_angle is not None:
            variables["travel_angle"] = travel_angle

        data = await self._client._graphql(q.CREATE_LOCOMOTION, variables, path="create_locomotion")
        data = data or {}
        motion = data.get("motion") or {}
        motion_id = motion.get("id")
        if not motion_id:
            raise UthanaError(400, "create_locomotion did not return motion id")
        return TextToMotionResult(character_id=character_id, motion_id=motion_id)

    def create_locomotion_sync(
        self,
        character_id: str,
        *,
        strides: int | None = None,
        move_speed: float | None = None,
        style_id: str | None = None,
        travel_angle: float | None = None,
    ) -> TextToMotionResult:
        """Generate locomotion for a character (sync)."""
        return asyncio.run(
            self.create_locomotion(
                character_id,
                strides=strides,
                move_speed=move_speed,
                style_id=style_id,
                travel_angle=travel_angle,
            )
        )

    async def list_locomotion_styles(self) -> List[str]:
        """Return all ``style_id`` values accepted by :meth:`create_locomotion`."""
        return await self._client._graphql(
            q.LOCOMOTION_STYLES,
            path="locomotion_styles",
            path_default=[],
            return_type=List[str],
        )

    def list_locomotion_styles_sync(self) -> List[str]:
        """Return locomotion style IDs (sync)."""
        return asyncio.run(self.list_locomotion_styles())
