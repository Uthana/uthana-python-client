"""Offline contract for mirrored motion copies."""

import json

import httpx
import pytest

from uthana import Uthana
from uthana.graphql import q


def client_for(handler):
    return Uthana(
        "synthetic", telemetry=False, trust_env=False, transport=httpx.MockTransport(handler)
    )


@pytest.mark.parametrize("name", [None, "Left-handed swing"])
async def test_mirror_sends_source_and_optional_name(name):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(
            200, json={"data": {"mirror_motion": {"motion": {"id": "mirrored1", "name": "Copy"}}}}
        )

    client = client_for(handler)
    try:
        assert (await client.motions.mirror("motion1", name))["id"] == "mirrored1"
        assert len(calls) == 1
        assert calls[0]["query"] == q.MIRROR_MOTION
        assert calls[0]["variables"] == {"motion_id": "motion1", "motion_name": name}
    finally:
        client.close()


@pytest.mark.parametrize(
    ("motion_id", "name"), [("", None), ("  ", None), (None, None), ("motion1", ""), ("motion1", 7)]
)
async def test_mirror_invalid_inputs_do_not_submit(motion_id, name):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500)

    client = client_for(handler)
    try:
        with pytest.raises(ValueError):
            await client.motions.mirror(motion_id, name)
        assert not calls
    finally:
        client.close()
