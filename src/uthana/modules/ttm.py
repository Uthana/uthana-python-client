# (c) Copyright 2026 Uthana, Inc. All Rights Reserved

"""Text to motion: generate animations from natural language prompts."""

from __future__ import annotations

import asyncio
import math
from typing import cast

from ..graphql import q
from ..models import models
from ..types import (
    Job,
    LibrarySearchResult,
    TextToMotionResult,
    TtmJobModelType,
    TtmModelType,
    UthanaCharacters,
    UthanaError,
)
from ..utils import normalize_model_name
from ._base import _BaseModule, require_job_id


class TtmModule(_BaseModule):
    """Text to motion: generate animations from natural language prompts."""

    async def create(
        self,
        prompt: str,
        *,
        model: TtmModelType | None = None,
        character_id: str | None = None,
        foot_ik: bool | None = None,
        length: float | None = None,
        cfg_scale: float | None = None,
        seed: int | None = None,
        internal_ik: bool | None = None,
    ) -> TextToMotionResult:
        """Generate a 3D character animation from a natural language prompt.

        Model defaults to the value in models.toml when omitted or set to "auto".
        """
        resolved: str = normalize_model_name(model) if model is not None else models.ttm.default
        mutation, variables = self._client._prepare_and_select_text_to_motion(
            model=cast(TtmModelType, resolved),
            prompt=prompt,
            character_id=character_id,
            foot_ik=foot_ik,
            length=length,
            cfg_scale=cfg_scale,
            seed=seed,
            internal_ik=internal_ik,
        )
        data = await self._client._graphql(
            mutation,
            variables,
            path="create_text_to_motion",
            submission_field="create_text_to_motion",
        )
        motion = data.get("motion") if isinstance(data, dict) else None
        motion_id = motion.get("id") if isinstance(motion, dict) else None
        if not isinstance(motion_id, str) or not motion_id.strip():
            raise UthanaError(
                502,
                "Text-to-motion returned no valid ID. Check your motions before resubmitting.",
                kind="uncertain",
            )
        if character_id is None:
            character_id = UthanaCharacters.tar
        return TextToMotionResult(character_id=character_id, motion_id=motion_id)

    def create_sync(
        self,
        prompt: str,
        *,
        model: TtmModelType | None = None,
        character_id: str | None = None,
        foot_ik: bool | None = None,
        length: float | None = None,
        cfg_scale: float | None = None,
        seed: int | None = None,
        internal_ik: bool | None = None,
    ) -> TextToMotionResult:
        """Generate a 3D character animation from a natural language prompt (sync)."""
        return asyncio.run(
            self.create(
                prompt,
                model=model,
                character_id=character_id,
                foot_ik=foot_ik,
                length=length,
                cfg_scale=cfg_scale,
                seed=seed,
                internal_ik=internal_ik,
            ),
        )

    async def copy_from_library(
        self, prompt: str, *, character_id: str | None = None
    ) -> LibrarySearchResult:
        """Find the library motion that best matches a prompt and add it to your organization.

        Uthana searches its shared library and your organization's labeled motions.
        It copies the closest match and charges per second of the copied clip,
        even if the match is weak. See https://uthana.com/pricing for current rates.
        """
        variables = {"prompt": prompt, "character_id": character_id}
        data: object = await self._client._graphql(
            q.LIBRARY_SEARCH,
            variables,
            path="create_text_to_motion",
            submission_field="create_text_to_motion",
        )
        motion = data.get("motion") if isinstance(data, dict) else None
        motion_id = motion.get("id") if isinstance(motion, dict) else None
        if not isinstance(motion_id, str) or not motion_id.strip():
            raise UthanaError(
                502,
                "Library copy returned no motion ID and may have succeeded. "
                "Inspect existing work before resubmitting.",
                kind="uncertain",
            )
        # A valid ID establishes the result; optional malformed metadata stays unknown.
        name = motion.get("name") if isinstance(motion, dict) else None
        tags = motion.get("tags") if isinstance(motion, dict) else None
        raw_score = tags.get("Distance") if isinstance(tags, dict) else None
        score = None
        if not isinstance(raw_score, bool) and isinstance(raw_score, (int, float)):
            try:
                numeric_score = float(raw_score)
            except OverflowError:
                pass
            else:
                if math.isfinite(numeric_score):
                    score = numeric_score
        return LibrarySearchResult(
            character_id=character_id if character_id is not None else UthanaCharacters.tar,
            motion_id=motion_id,
            name=name if isinstance(name, str) else None,
            match_score=score,
        )

    def copy_from_library_sync(
        self, prompt: str, *, character_id: str | None = None
    ) -> LibrarySearchResult:
        """Find and copy the best-matching library motion (sync). Charged; see copy_from_library."""
        return asyncio.run(self.copy_from_library(prompt, character_id=character_id))

    async def library_search(
        self, prompt: str, *, character_id: str | None = None
    ) -> LibrarySearchResult:
        """Compatibility alias for copy_from_library; this copies a motion and is charged."""
        return await self.copy_from_library(prompt, character_id=character_id)

    def library_search_sync(
        self, prompt: str, *, character_id: str | None = None
    ) -> LibrarySearchResult:
        """Compatibility alias for copy_from_library_sync; this copies a motion and is charged."""
        return asyncio.run(self.library_search(prompt, character_id=character_id))

    async def create_job(
        self,
        prompt: str,
        *,
        model: TtmJobModelType,
        character_id: str | None = None,
        length: float | None = None,
        rewrite_prompt: bool | None = None,
        fast: bool = False,
    ) -> Job:
        """Submit an async text-to-motion job (TTM 3.0). Returns a Job to poll via jobs.get().

        ``fast=True`` uses the faster TTM 3.0 variant.
        ``fast=False`` (default) uses standard TTM 3.0.

        Available to any account on the pay-as-you-go plan. See https://uthana.com/pricing.
        """
        variables = {
            "prompt": prompt,
            "model": normalize_model_name(model),
            "character_id": character_id,
            "length": length,
            "rewrite_prompt": rewrite_prompt,
            "fast": fast,
        }
        data = await self._client._graphql(
            q.CREATE_TEXT_TO_MOTION_JOB,
            variables,
            path="create_text_to_motion_job.job",
            submission_field="create_text_to_motion_job",
            return_type=Job,
        )
        return require_job_id(data)

    def create_job_sync(
        self,
        prompt: str,
        *,
        model: TtmJobModelType,
        character_id: str | None = None,
        length: float | None = None,
        rewrite_prompt: bool | None = None,
        fast: bool = False,
    ) -> Job:
        """Submit an async text-to-motion job (TTM 3.0), blocking.

        Returns a Job to poll via jobs.get_sync(). Available to any account on the
        pay-as-you-go plan. See https://uthana.com/pricing.
        """
        return asyncio.run(
            self.create_job(
                prompt,
                model=model,
                character_id=character_id,
                length=length,
                rewrite_prompt=rewrite_prompt,
                fast=fast,
            )
        )
