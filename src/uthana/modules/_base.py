# (c) Copyright 2026 Uthana, Inc. All Rights Reserved

"""Base class for API modules."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, Literal, TypeVar

import httpx

from ..types import UthanaError

if TYPE_CHECKING:
    from ..client import Uthana


class _BaseModule:
    """Base for modules that delegate to the Uthana client instance."""

    def __init__(self, client: Uthana) -> None:
        self._client = client


_CONFIRMED_REJECTIONS = {
    "create_image_to_pose": "PoseImageError",
    "create_motion_edit_job": "InvalidMotionEditPrompt",
}


def _unconfirmed(error: UthanaError, field: str) -> bool:
    if error.kind == "http" and (
        error.response_truncated
        or error.status_code in (408, 499)
        or not 400 <= error.status_code < 500
    ):
        return True
    response = error.response_data
    if error.kind not in ("graphql", "http") or response is None:
        return False
    data = response.get("data")
    if data is not None and data != {field: None}:
        return True
    if "errors" not in response:
        return "data" in response
    errors = response["errors"]
    if not isinstance(errors, list) or not errors:
        return True
    for item in errors:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("message"), str)
            or not item["message"].strip()
        ):
            return True
        if "path" not in item and "data" not in response:
            continue  # Variable validation failed before execution.
        if (
            "data" not in response
            or item.get("path") != [field]
            or not isinstance(item.get("type"), str)
        ):
            return True
        if item["type"] not in (
            "LoginRequired",
            "RoleRequired",
            "UserAccessRequired",
            "RegionRestricted",
            "JobLimitExceeded",
            "InsufficientBalance",
            _CONFIRMED_REJECTIONS.get(field),
        ):
            return True
    return False


@contextmanager
def paid_submission(field: str) -> Iterator[None]:
    """A response can fail after the server has accepted a paid mutation."""
    try:
        yield
    except (httpx.PoolTimeout, httpx.ConnectTimeout, httpx.ConnectError):
        raise
    except (httpx.TransportError, httpx.DecodingError, UthanaError) as error:
        if isinstance(error, UthanaError) and not _unconfirmed(error, field):
            raise
        status = (
            error.status_code if isinstance(error, UthanaError) and error.kind == "http" else 502
        )
        response = error.response_data if isinstance(error, UthanaError) else None
        if response is not None and field in (
            "create_motion_edit_job",
            "create_image_to_pose",
            "create_text_to_motion_job",
            "create_video_to_motion",
        ):
            # Only trust IDs in the submitted field, never a top-level provider value.
            response = response.copy()
            response.pop("job_id", None)
            data = response.get("data")
            submission = data.get(field) if isinstance(data, dict) else None
            job = submission.get("job") if isinstance(submission, dict) else None
            job_id = submission_id(job)
            if job_id is not None:
                response["job_id"] = job_id
        raise UthanaError(
            status,
            "Submission was not confirmed. Check existing jobs or assets before resubmitting.",
            kind="uncertain",
            response_data=response,
            response_truncated=error.response_truncated if isinstance(error, UthanaError) else None,
        ) from error


_Record = TypeVar("_Record", bound=Mapping[str, object])
_Resource = Literal["job", "motion", "character"]


def submission_id(record: object) -> str | None:
    record_id = record.get("id") if isinstance(record, dict) else None
    return record_id if isinstance(record_id, str) and record_id.strip() else None


def require_submission_id(record: _Record, resource: _Resource) -> _Record:
    """Keep the original record and its metadata once we can identify the result."""
    if submission_id(record) is None:
        raise UthanaError(
            502,
            f"Submission returned no valid {resource} ID and may have succeeded. "
            f"Check existing {resource}s before resubmitting.",
            kind="uncertain",
        )
    return record


def submitted_record(submission: object, resource: _Resource) -> dict:
    record = submission.get(resource) if isinstance(submission, dict) else None
    return require_submission_id(record if isinstance(record, dict) else {}, resource)
