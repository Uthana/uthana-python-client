# (c) Copyright 2026 Uthana, Inc. All Rights Reserved

"""Base class for API modules."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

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
    if error.kind == "http":
        return error.status_code >= 500
    response = error.response_data
    if error.kind != "graphql" or response is None:
        return False
    data = response.get("data")
    if isinstance(data, dict) and data.get(field) is not None:
        return True
    errors = response.get("errors")
    if not isinstance(errors, list):
        return "data" in response
    for item in errors:
        if isinstance(item, dict):
            if (
                item.get("path") == [field]
                and isinstance(item.get("type"), str)
                and item["type"]
                in (
                    "LoginRequired",
                    "RoleRequired",
                    "UserAccessRequired",
                    "RegionRestricted",
                    "JobLimitExceeded",
                    "InsufficientBalance",
                    _CONFIRMED_REJECTIONS.get(field),
                )
            ):
                continue
            if "path" in item:
                return True
        if "data" in response:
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
        raise UthanaError(
            status,
            "Submission was not confirmed. Check existing jobs or motions before resubmitting.",
            kind="uncertain",
            response_data=error.response_data if isinstance(error, UthanaError) else None,
        ) from error
