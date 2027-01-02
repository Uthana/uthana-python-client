# uthana-python-client

[![PyPI version](https://badge.fury.io/py/uthana.svg)](https://badge.fury.io/py/uthana)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)

A Python client for Uthana: generate lifelike human motion from text or 2D video, create and auto-rig characters, and manage your motions.

📖 [Full API documentation](https://uthana.com/docs/api) · 🤖 [Context7 page](https://context7.com/websites/uthana_api)

## Install

```bash
pip install uthana
```

## Workflow and integration controls

The client can supply the same API operations to applications, scripts, and MCP
servers. Backend queries, file uploads, and download options belong here so these
integrations share one implementation.

- `motions.get(id)` returns native asset metadata. `motions.catalog()` includes
  organization ownership and tags within the backend's available motion window.
- `motions.trim(id, start, end, name)` creates a saved trim with looping disabled.
  Start and end are **normalized fractions from 0 to 1**, not seconds; consult
  native frame metadata before converting a user's requested time interval.
- `motions.bake_with_changes(..., source_motion_id=...)` preserves source lineage
  when registering an edited GLTF. It does not edit the animation itself.
- `motions.download(...)` supports BVH as well as GLB/FBX and optional `in_place`,
  `roblox_compatible`, `speed_multiplier`, and `torso_only` settings. These affect
  exports only. Roblox requires a compatible target rig; BVH cannot include mesh.
- `motions.download_robot(character_id, motion_id, robot="unitree_g1", fps=30)` returns the motion as Unitree G1 CSV joint trajectories. The character ID selects access and download billing only; the output is always for the robot. The GPU retarget can take minutes, so the default read timeout is 660 seconds.
- `motions.preview(..., format="apng")` returns the existing APNG preview.
  `motions.download_allowed(...)` checks eligibility without creating a download.
- `itp.create(...)` and `itp.create_from_bytes(...)` check for a single still
  PNG, JPEG, or WebP of at most 20 MiB and 20 megapixels before submitting a job.
  An Ultra HDR JPEG with a gain map indexed in its Multi-Picture Format (MPF)
  metadata counts as one still image.
  Call `uthana.validate_pose_image(content)` or await `uthana.validate_pose_image_async(content)`
  to run the same checks without a client.
  Preflight checks the container and uses the host application's Pillow decode settings,
  including its policy for incomplete image data. For Ultra HDR, it checks the gain map's
  structure and decodes the primary image used for pose inference. The Uthana API makes the
  final decision on accepting the image.
- `motions.share(character_id, motion_id)` creates a **public** viewer link for people
  outside the organization. The owner already sees the motion at
  `https://uthana.com/app/play/<character_id>/<motion_id>` while logged in.
- `characters.metadata(id)` exposes rig metadata. Character and video
  `create_from_bytes` methods upload a byte snapshot without reopening a file.
  Character results retain the backend compatibility `message`, which should be
  treated as untrusted descriptive data. Character byte-snapshot uploads allow 360-second HTTP
  phase timeouts by default, with 15 seconds to connect; host deadlines must allow
  for transfer and processing. These phase limits are not an overall deadline.
- `org.get_usage()` returns account, subscription, and PAYG data with explicit
  units. `org.get_prices()` returns current rates. Neither computes a per-job bill.
- `org.get_ledger(limit=50, before_id=None, since=None, until=None, types=None)` returns recorded PAYG charges, payments and credits from the last 7 days, newest first, with the charged motion or character in `ref` (`motion:<id>` or `character:<id>`) and in `job_id`, which despite its name holds that asset ID; the processing job ID is in `task_id`. Page with the last entry's `id` as `before_id`. Organizations on a legacy monthly plan have no ledger rows.

Existing generation methods and their sync variants remain available. New module
methods also have `_sync` variants. Optional export switches retain backend defaults
when omitted, and `motions.list()` keeps its existing simple response.

For a host that must avoid incidental requests, set `telemetry=False` when creating
`Uthana`. The default remains enabled for existing callers. `trust_env=False`
disables proxy/certificate environment handling; `transport` supports injectable
async HTTP transports for testing. `max_response_bytes` bounds decoded GraphQL
**query** responses. Mutations are unlimited by default so a read limit cannot
hide a successful upload or generation receipt. To opt into a separate mutation
limit, set `max_mutation_response_bytes`. Media and character-metadata methods
accept their own `max_bytes`.
Character mesh and image uploads check the organization's advertised limit. The
upload API enforces the policy when using a caller-supplied transport or when custom
HTTPX auth is combined with a configured query response limit. Byte
snapshots also have client defaults of 128 MiB for meshes and 16 MiB for reference
images. File uploads retain streaming and the configured client
timeout; pass `max_bytes` to opt into a bounded snapshot. Bounded character file
uploads use the same 360-second phase timeout (15 seconds to connect) as byte
uploads unless `timeout` is explicitly supplied. Call `close()`
when finished. No automatic mutation retries or redirect following are added.

`UthanaError` retains its status and message and adds `kind` plus optional structured
`response_data` for HTTP/GraphQL failures. Those fields may contain provider data;
agent-facing integrations should redact them and distinguish uncertain submission
from a confirmed rejection. If a successful HTTP mutation response exceeds its
explicit byte limit, `kind="uncertain"` means the write may have completed, but its
receipt could not be read. Do not automatically resubmit: inspect the job or asset
using any known ID, reconcile with the host's saved request record, or ask support
if no receipt is available. A query/media overflow remains `kind="response_too_large"`.

For text-to-motion, video-to-motion, image-to-pose, edits, mirroring, library
copies, character uploads, and text-to-character, a lost response can mean the server accepted
the submission. The client reports `kind="uncertain"` for redirects, HTTP 408,
499 and 5xx responses, and unconfirmed GraphQL execution errors. It never
automatically resubmits these requests. Connection and pool failures before
submission remain HTTPX exceptions.

- For edit, image-to-pose, video-to-motion, and `ttm.create_job` submissions,
  check `(error.response_data or {}).get("job_id")` on an uncertain error.
  If you have a job ID, call `await uthana_client.jobs.get(job_id)`.
  Otherwise, check recent jobs.
- For operations that return a motion or character directly, ignore any
  top-level `job_id` in the response. Check your organization's assets instead.
  A missing result doesn't prove the submission failed.

Video uploads have a hard 200 MiB maximum, including byte snapshots and calls with `max_bytes=None`. A smaller `max_bytes` still applies. The API limits organizations without an active payment method or agreement to 50 MiB.

Video-to-motion uploads accept MP4, MOV, and AVI. WebM input is not supported by
the backend; WebM **preview downloads** remain available.

## API key

You need an Uthana account and API key. [Sign up for free](https://uthana.com), then get your API key from [account settings](https://uthana.com/app/settings) once logged in. For full setup, verification, and capabilities, see the [Uthana API docs](https://uthana.com/docs/api/).

## Quick start

### Context7

[Context7](https://context7.com/) helps LLMs and AI code editors pull up-to-date documentation instead of relying on stale training data. Use it in prompts, e.g.: "How do I create a text-to-motion animation with the Uthana API? use context7 library /websites/uthana_api". Add Uthana as a source: [context7.com/websites/uthana_api](https://context7.com/websites/uthana_api), then [install Context7](https://github.com/upstash/context7#installation) in your IDE.

### Async by default

All methods are **async** and return coroutines. Use `await` inside an async function and `asyncio.run()` to execute. Async calls are non-blocking: the event loop can run other tasks while waiting on I/O, which is ideal for concurrent requests or UI applications.

Sync variants exist for every method, suffixed with `_sync`. These block until the request completes and are simpler for scripts or when you don't need concurrency.

```python
import asyncio
from uthana import Uthana

uthana_client = Uthana("your-api-key")

# Async (non-blocking)
async def async_example():
    output = await uthana_client.ttm.create("a person walking")
    data = await uthana_client.motions.download(output.character_id, output.motion_id, output_format="glb")
    return data

data = asyncio.run(async_example())

# Sync (blocking)
def sync_example():
    output = uthana_client.ttm.create_sync("a person walking")
    data = uthana_client.motions.download_sync(output.character_id, output.motion_id, output_format="glb")
    return data

data = sync_example()
```

## Text to motion (ttm)

[Docs: Text to motion](https://uthana.com/docs/api/capabilities/text-to-motion)

Generate 3D character animations from natural language prompts.

```python
import asyncio
from uthana import Uthana, UthanaCharacters

uthana_client = Uthana("your-api-key")


async def text_to_motion():
    # Basic usage (default model: text-to-motion-1.0)
    output = await uthana_client.ttm.create("a person walking forward")
    print(output.character_id, output.motion_id)

    # Use a specific character (default is Tar)
    output = await uthana_client.ttm.create(
        "a person dancing",
        character_id=UthanaCharacters.ava,
    )

    # Explicit model and advanced options
    output = await uthana_client.ttm.create(
        "a person waving hello",
        model="text-to-motion-2.0",
        character_id=UthanaCharacters.manny,
        length=5.0,
        cfg_scale=2.5,
        seed=42,
    )

    # Download the motion
    data = await uthana_client.motions.download(
        output.character_id,
        output.motion_id,
        output_format="glb",
        fps=30,
    )


asyncio.run(text_to_motion())
```

**Available models:** `text-to-motion-1.0` (default), `text-to-motion-2.0`.

### Copy a matching library motion (ttm.copy_from_library)

Use `ttm.copy_from_library` when you want an existing clip. It searches Uthana’s shared library and your organization’s labeled motions, then saves the closest match in your organization. You pay per second for that one clip, even if the match is poor.

```python
result = await uthana_client.ttm.copy_from_library("a person stepping back to block", character_id=UthanaCharacters.manny)
print(result.motion_id, result.name, result.match_score)
```

Preview the copy using `result.motion_id`. For synchronous code, use `ttm.copy_from_library_sync`.

See [uthana.com/pricing](https://uthana.com/pricing) for current rates.

## Image to pose

Image-to-Pose turns a photo of a person into a 3D pose you can apply to a character. Uthana estimates the position of the body and hands and saves it as a single frame in your motion library. For example, you can use a photo of someone waving to set your character’s starting pose.

Choose a PNG, JPEG or WebP still up to 20 MiB and 20 megapixels. For best results, keep one person’s whole body and hands visible. Uthana charges only for a successfully saved pose.

The submission returns a job ID. Poll the job for the saved motion ID, then use that ID and the same character ID to download the pose.

```python
from uuid import uuid4

request_id = str(uuid4())  # Save this with the image before submitting.
job = await uthana_client.itp.create("pose.webp", character_id=character_id, request_id=request_id)
job_id = job["id"]  # Save this ID with the request ID before polling.
print("Pose job", job_id)
finished = await uthana_client.jobs.wait(job_id)
result = finished.get("result")
pose = result.get("result") if isinstance(result, dict) else None
pose_id = pose.get("id") if isinstance(pose, dict) else None
if not isinstance(pose_id, str) or not pose_id.strip():
    raise ValueError(f"Check job {job_id} before submitting another pose.")
print(pose_id)
```

`jobs.wait` returns only when the status is `FINISHED`. It raises `UthanaError` on `FAILED`. If polling times out or the result has no motion ID, inspect `await uthana_client.jobs.get(job_id)` before trying again.

If you lose the submission response, check `await uthana_client.jobs.list("ImageToPose")`. Reuse the request ID only with identical inputs. If the job reports “No person detected,” choose a clearer image and a new request ID.

See also [Timeouts and lost responses](https://uthana.com/docs/api/common-pitfalls#timeouts-and-lost-responses).

See [uthana.com/pricing](https://uthana.com/pricing) for current rates.

## Edit a motion

To raise a character’s hand without changing the rest of a wave, tell Uthana what to change and what to keep. Pass the source motion’s ID and a prompt of up to 2,000 characters. Include `character_id` if the character’s proportions affect the edit.

Uthana keeps the original and charges for each saved edit, even if it comes with a warning. Record the printed job ID so you can resume after a restart. In an app, save `job["id"]` alongside the source motion ID in your database before polling.

```python
from uthana import UthanaError

try:
    job = await uthana_client.motions.create_edit_job(
        motion_id, "Raise the waving hand above the head. Keep the timing and foot placement.",
    )
except UthanaError as error:
    if error.kind == "uncertain":
        job_id = (error.response_data or {}).get("job_id")
        if job_id:
            print("Check this job before resubmitting:", job_id)
        else:
            print("Check recent jobs before resubmitting. Another saved edit costs extra.")
    raise

print("Edit job", job["id"])
finished = await uthana_client.jobs.wait(job["id"], timeout_seconds=900)
result = finished.get("result")
edit = result.get("result") if isinstance(result, dict) else None
if not isinstance(edit, dict) or not isinstance(edit.get("id"), str) or not edit["id"].strip():
    raise ValueError(f"Check job {job['id']} for the saved motion ID.")
print(edit["id"])
if edit.get("warning"):
    print(edit["warning"])
```

The 15-minute limit only stops the client from waiting. To resume after a timeout or restart, pass the saved ID to `await uthana_client.jobs.wait(job_id)`.

If you lost the ID or never got a response, use `await uthana_client.jobs.list("MotionEdit")` to find recent edits. Compare submission times, then inspect a candidate with `await uthana_client.jobs.get(job_id)`. A missing entry doesn’t prove the request failed. Submitting again can lead to a second charge.

See also [Timeouts and lost responses](https://uthana.com/docs/api/common-pitfalls#timeouts-and-lost-responses).

For synchronous code, use `motions.create_edit_job_sync` and `jobs.wait_sync`.

See [uthana.com/pricing](https://uthana.com/pricing) for current rates.

## Text to motion 3.0 async job (ttm.create_job)

`text-to-motion-3.0` runs as an async job and returns a job dict to poll — the same pattern as video-to-motion. Available to any account on the [pay-as-you-go plan](https://uthana.com/pricing).

```python
import asyncio
from uthana import Uthana, UthanaCharacters

uthana_client = Uthana("your-api-key")


async def ttm_async_job():
    # Submit the job
    job = await uthana_client.ttm.create_job(
        "a person doing jumping jacks",
        model="text-to-motion-3.0",
        length=8,            # optional, 4–10 seconds
        rewrite_prompt=True, # optional, default True
        fast=True,           # optional; omit or False for standard TTM 3.0
        character_id=UthanaCharacters.tar,  # optional
    )

    # Poll until finished
    while job["status"] not in ("FINISHED", "FAILED"):
        await asyncio.sleep(5)
        job = await uthana_client.jobs.get(job["id"])
    if job["status"] == "FINISHED":
        motion_id = job["result"]["result"]["id"]
        print(motion_id)


asyncio.run(ttm_async_job())
```

Sync variant: `uthana_client.ttm.create_job_sync(...)`.

## Locomotion

[Docs: Locomotion](https://uthana.com/docs/api/capabilities/locomotion)

Generate controllable, loopable travel motion for a character (stride count, speed, style, direction).

```python
import asyncio
from uthana import Uthana, UthanaCharacters

uthana_client = Uthana("your-api-key")


async def locomotion_example():
    styles = await uthana_client.motions.list_locomotion_styles()
    print("Available style_id values:", styles)

    output = await uthana_client.motions.create_locomotion(
        UthanaCharacters.tar,
        strides=2,
        move_speed=1.3,
        style_id="neutral_male_a",
        travel_angle=0,
    )
    print(output.character_id, output.motion_id)


asyncio.run(locomotion_example())
```

## Loop an existing motion

[Docs: Stitch & loop motions](https://uthana.com/docs/api/capabilities/stitch-loop-motions)

The simplified looping API is a **preview API** and may change. It returns a new
`Motion` synchronously, preserving the source motion. Both async and `_sync`
variants are available.

```python
looped = await uthana_client.motions.create_looped_motion(
    character_id, motion_id,
    trim_start_pct=0.0, trim_end_pct=1.0,
    zone_duration=2.0, loop_mode="closed", zone_mode="modify",
)
print(looped["id"])
```

Trim bounds are normalized fractions (`0 <= start < end <= 1`), and the transition
is a positive number of seconds. `closed` returns to the start; `open` continues
travel. `modify` changes existing frames, while `extend` adds transition frames.
An open loop may specify `zone_end_position={"x": 1.0, "y": 2.0,
"facing_angle": 0.5}`: planar x/y coordinates and an optional facing angle in
radians. Omit the target to let the API infer travel. The SDK rejects nonfinite
values, booleans, invalid modes, and targets on closed loops before submission.
Omitting `timeout` (or passing `None`) uses 360-second HTTP phase limits with a
15-second connect limit, independently of the general client timeout. An explicit
`timeout` accepts seconds or `httpx.Timeout` and overrides those limits.

Looping uses the published stitching/looping price per generated output second;
it is not a free trim. Inspect the resulting motion's duration and repeated
playback before claiming a seamless loop.

## Mirror a motion

To turn a right-handed swing into a left-handed swing, mirror the motion. This swaps left and right across the whole body, including steps and turns. The copy keeps the original duration and frame rate. Uthana charges per second of output and keeps the source motion.

```python
mirrored = await uthana_client.motions.mirror(motion_id, name="Left-handed swing")
print(mirrored["id"])
```

Use the returned motion ID to preview the copy. If you omit `name`, Uthana adds `(mirrored)` to the source name. For synchronous code, use `motions.mirror_sync`.

If you lose the response, check your organization's motions with `await uthana_client.motions.list_paged(source="mine")`. Pass each `next_cursor` as `cursor`, keeping `source="mine"`, until the cursor is `None`. Compare names and creation times, then preview likely matches. This works even for short names like “Go” that you can't search for directly. A missing result doesn't confirm failure. Submitting again can create a second copy and charge you again.

See [uthana.com/pricing](https://uthana.com/pricing) for current rates.

## Stitch motions

### Simple join

Join two motions with automatic positioning. The server handles sampling and alignment.

```python
result = await uthana_client.motions.stitch({
    "character_id": character_id,
    "steps": [
        {"motion_id": first_motion_id},
        {"motion_id": second_motion_id},
    ],
})
print(result["motion"]["id"], result["resolved_steps"])
```

### Join with ranges and positioning

Select source intervals and place the second motion one meter forward and half a meter right of the first motion’s ending pelvis, turned 45 degrees right. Placement is relative to the first motion’s ending facing.

```python
result = await uthana_client.motions.stitch({
    "character_id": character_id,
    "steps": [
        {
            "motion_id": first_motion_id,
            "trim_start_frame": 12, "trim_end_frame": 60,
            "transition_duration_seconds": 1.5,
            "transition_forward_meters": 1.0, "transition_right_meters": 0.5, "transition_facing_degrees": 45.0,
        },
        {
            "motion_id": second_motion_id,
            "trim_start_seconds": 0.5, "trim_end_seconds": 3.0,
        },
    ],
})
print(result["motion"]["id"], result["resolved_steps"])
```

Choose ranges that fit your source motions and leave the required transition context. Frame indices use each source’s native FPS; do not mix frames and seconds within one range. Inspect `resolved_steps` and review playback before accepting the result.

The sync equivalent is `motions.stitch_sync(request)`. See [stitching](docs/stitching.md) for native frame/second ranges, relative placement, and recovery. Existing sampled-pose callers can use the [legacy method](docs/legacy-stitching.md).

See [uthana.com/pricing](https://uthana.com/pricing) for current rates.

## Video to motion (vtm)

[Docs: Video to motion](https://uthana.com/docs/api/capabilities/video-to-motion)

Extract motion capture from video files. Returns a job to poll until complete.

```python
import asyncio
from uthana import Uthana, UthanaCharacters

uthana_client = Uthana("your-api-key")


async def video_to_motion():
    # Default model: video-to-motion-2.0 (single base motion)
    job = await uthana_client.vtm.create("path/to/dance.mp4", motion_name="my_dance")

    # Use video-to-motion-2.1 for DCM refinement motion IDs
    # job = await uthana_client.vtm.create(
    #     "path/to/dance.mp4", motion_name="my_dance", model="video-to-motion-2.1"
    # )

    while job["status"] not in ("FINISHED", "FAILED"):
        await asyncio.sleep(5)  # Non-blocking; other tasks can run while waiting
        job = await uthana_client.jobs.get(job["id"])
    if job["status"] == "FINISHED":
        motion_id = job["result"]["result"]["id"]
        data = await uthana_client.motions.download(
            UthanaCharacters.tar, motion_id, output_format="glb", fps=30
        )
        with open("dance.glb", "wb") as f:
            f.write(data)


asyncio.run(video_to_motion())
```

**Available models:** `video-to-motion-2.0` (default), `video-to-motion-2.1`, `video-to-motion-3.0`.

## Characters

[Docs: Auto-rig / add a character](https://uthana.com/docs/api/capabilities/auto-rig-and-add-character) · [Download a character](https://uthana.com/docs/api/capabilities/downloading-character)

When you upload a humanoid mesh with `auto_rig=True`, you can set two options on `characters.create_from_file` or `characters.create_from_bytes`.

- Set `auto_rig_strip_namespace=True` to remove prefixes such as `mixamorig:` from joint names.
- Set `auto_rig_feet_on_floor=True` to place the feet on the floor in the default pose. By default, the hips sit at the origin.

```python
import asyncio
from uthana import Uthana

uthana_client = Uthana("your-api-key")


async def manage_characters():
    # Upload and auto-rig a character from a file
    output = await uthana_client.characters.create_from_file("path/to/character.glb")
    print(output.character_id)
    print(output.auto_rig_confidence)  # 0–1.0, higher is better

    # Download the rigged character
    data = await uthana_client.characters.download(output.character_id, output_format="glb")
    with open("character_rigged.glb", "wb") as f:
        f.write(data)

    # List all characters
    for c in await uthana_client.characters.list():
        print(c.get("id"), c.get("name"))

    # Text-to-character: one-shot with callback
    result = await uthana_client.characters.create_from_prompt(
        prompt="a knight in shining armor",
        name="Knight",
        on_previews_ready=lambda previews: previews[0]["key"],
    )
    print(result.character.get("id"))

    # Text-to-character: async callback (e.g. show a UI and return the chosen key)
    result = await uthana_client.characters.create_from_prompt(
        prompt="a futuristic soldier",
        on_previews_ready=lambda previews: show_picker_ui(previews),
    )

    # Text-to-character: two-step (inspect previews before confirming)
    pending = await uthana_client.characters.create_from_prompt(prompt="a futuristic soldier")
    # pending.previews is a list of {"key": ..., "url": ...} — show them to the user
    result = await uthana_client.characters.generate_from_image(pending, pending.previews[0]["key"])

    # Image-to-character: upload an image file (always one-shot)
    result = await uthana_client.characters.create_from_image("path/to/reference.png")

    # Read one character (includes the owning org_id), then rename, soft-delete, or restore it.
    # Motions are kept when a character is deleted.
    character = await uthana_client.characters.get(result.character["id"])
    await uthana_client.characters.rename(result.character["id"], "New name")
    deleted = await uthana_client.characters.delete(result.character["id"])
    print(deleted["deleted"])  # deletion timestamp
    await uthana_client.characters.restore(result.character["id"])


asyncio.run(manage_characters())
```

For text-to-character, the client checks the character ID and preview keys before
calling your picker. Return one of those keys to start generation. If the preview
response is missing or incomplete, the client raises `UthanaError` with
`kind="uncertain"` and stops before generation. Check existing work before
submitting the prompt again.

### Resumable image-to-character integration

`characters.create_from_image(path)` retains its existing one-shot behavior:
unbounded streaming unless `max_bytes` is supplied, the configured client timeout,
and no per-call `include_fingers` or `timeout` option. Use the two-step API below
when you need its longer operation defaults or explicit controls.
Integrations that must persist intermediate IDs can instead use two public steps:

```python
from pathlib import Path
import httpx

pending = await uthana_client.characters.prepare_from_image_bytes(
    "reference.png", Path("reference.png").read_bytes(),
    timeout=httpx.Timeout(360, connect=15),
)
# Persist pending.character_id and pending.previews[0]["key"] before proceeding.
result = await uthana_client.characters.generate_from_image(
    pending, pending.previews[0]["key"], name="My character", include_fingers=True,
    timeout=httpx.Timeout(660, connect=15),
)
print(result.character["id"])
```

Preparation accepts a nonempty PNG/JPEG byte snapshot within your organization's upload limit.
The calling integration should validate image content and dimensions. Preparation
returns an intermediate character ID and image key, not a finished rig. Both
steps are synchronous API operations despite the async Python interface; set a
host deadline long enough for both stages and transfer. The SDK does not save
receipts or retry mutations. After an uncertain response, inspect the existing
character before attempting another paid generation. A confirmed rejection of
finalization can be retried explicitly using the persisted preparation result.
Preparation defaults to 360-second HTTP phase limits; finalization through
`generate_from_image` defaults to 660 seconds. Both allow 15 seconds to connect.
Omitted/`None` timeouts use these operation defaults instead of the general client
timeout; explicit seconds or `httpx.Timeout` overrides are honored. Host deadlines
must cover both stages and transfer. Omitted `name` and `include_fingers` retain
the backend defaults. Sync variants use the same limits. Character generation
retains its published price.

## Motions

[Docs: Asset management](https://uthana.com/docs/api/capabilities/asset-management) · [Retargeting](https://uthana.com/docs/api/capabilities/retargeting)

List, download, preview, share, delete, rename, favorite, and bake motions.

```python
import asyncio
from uthana import Uthana, UthanaCharacters

uthana_client = Uthana("your-api-key")


async def manage_motions():
    # List all motions
    for m in await uthana_client.motions.list():
        print(m.get("id"), m.get("name"))

    # Download a motion
    data = await uthana_client.motions.download(
        UthanaCharacters.tar,
        "motion-id",
        output_format="glb",
        fps=30,
        no_mesh=False,
    )

    # Download the same motion as Unitree G1 robot CSV (billed like any other download)
    g1_csv = await uthana_client.motions.download_robot(UthanaCharacters.tar, "motion-id", fps=30)
    with open("unitree_g1_motion.csv", "wb") as f:
        f.write(g1_csv)

    # Download motion preview WebM (does not charge download seconds)
    preview_bytes = await uthana_client.motions.preview(character_id, motion_id)
    with open("preview.webm", "wb") as f:
        f.write(preview_bytes)

    # Share a motion with someone outside your organization. The link opens the 3D
    # viewer without an account and stays public, so only share what may be public.
    link = await uthana_client.motions.share(character_id, motion_id)
    print(link["preview_url"])  # https://uthana.com/app/preview/<character_id>/<motion_id>

    # Narrow the shared playback window with fractions of the motion's duration
    clip = await uthana_client.motions.share(character_id, motion_id, start=0.25, end=0.75)
    print(clip["preview_url"])  # ...?start=0.25&end=0.75

    # Rename a motion
    await uthana_client.motions.rename("motion-id", "New name")

    # Delete a motion (soft delete), then restore it
    await uthana_client.motions.delete("motion-id")
    await uthana_client.motions.restore("motion-id")

    # Favorite / unfavorite
    await uthana_client.motions.favorite("motion-id", True)

    # Bake custom GLTF animation data as a new motion for an existing character
    result = await uthana_client.motions.bake_with_changes(
        gltf_content, "My motion", character_id=character_id
    )
    print(result.motion_id, result.character_id)


asyncio.run(manage_motions())
```

## Organization and user (org)

[Docs: Account and organization](https://uthana.com/docs/api/capabilities/account-and-organization)

Get user and organization info, including quota.

```python
import asyncio
from uthana import Uthana

uthana_client = Uthana("your-api-key")


async def get_org_info():
    user = await uthana_client.org.get_user()
    print(user.get("id"), user.get("name"), user.get("email"))

    org = await uthana_client.org.get_org()
    print(org.get("name"))
    print(org.get("motion_download_secs_per_month_remaining"), "seconds remaining")


asyncio.run(get_org_info())
```

## Jobs

[Docs: Video to motion](https://uthana.com/docs/api/capabilities/video-to-motion) (job polling)

Poll async jobs (e.g. video to motion).

```python
import asyncio
from uthana import Uthana

uthana_client = Uthana("your-api-key")


async def poll_job():
    job = await uthana_client.jobs.get("job-id")
    print(job["status"])   # RESERVED, READY, FINISHED, FAILED
    print(job["result"])   # Result payload when FINISHED


asyncio.run(poll_job())
```

## Uthana characters

[Docs: Auto-rig / add a character](https://uthana.com/docs/api/capabilities/auto-rig-and-add-character)

Pre-built characters you can use without uploading your own:

| Attribute                | Character ID |
| ------------------------ | ------------ |
| `UthanaCharacters.tar`   | cXi2eAP19XwQ |
| `UthanaCharacters.ava`   | cmEE2fT4aSaC |
| `UthanaCharacters.manny` | c43tbGks3crJ |
| `UthanaCharacters.quinn` | czCjWEMtWxt8 |
| `UthanaCharacters.y_bot` | cJM4ngRqXg83 |

## Testing

Integration tests (`tests/test_client.py`) require `UTHANA_API_KEY`. Use `.env.local` (gitignored) or env vars:

```bash
# .env.local
UTHANA_API_KEY=your_key
UTHANA_DOMAIN=custom.uthana.com  # optional, for non-production
```

## Releasing and PyPI

The `uthana` package is published automatically. The workflow is:

1. In a PR, run `make set-version VERSION=1.2.3` to bump `pyproject.toml`, then commit and merge.
2. On merge to `main`, **`.github/workflows/release.yml`** detects that the new version is not yet on PyPI, runs tests, publishes via OIDC, and creates the `v1.2.3` git tag and GitHub Release.

Re-merging the same version is a no-op — the workflow checks PyPI before doing anything.

### Bump version in a branch

```bash
make set-version VERSION=1.2.3
```

Writes `1.2.3` to `pyproject.toml`. No git operations — just commit and open a PR.

### Manual publish (fallback if CI fails)

```bash
make release-publish-dry-run   # build + simulate, no upload
make release-publish           # build + publish for real
```

Both require a PyPI API token. Set `UV_PUBLISH_TOKEN` from your [PyPI account](https://pypi.org/manage/account/token/) then run the command. For TestPyPI, run directly:

```bash
uv run python scripts/release.py publish --dry-run --index testpypi
uv run python scripts/release.py publish --index testpypi
```

After a successful manual publish, create the git tag manually if CI did not:

```bash
git tag -a v1.2.3 -m "Release v1.2.3"
git push origin v1.2.3
```

### Auth: PyPI Trusted Publishing (OIDC)

The release workflow uses PyPI **Trusted Publishers** (OIDC) — no `PYPI_API_TOKEN` secret required. The Trusted Publisher must be configured on [pypi.org](https://pypi.org/manage/project/uthana/settings/publishing/) for this repository and workflow file (`release.yml`).

## Type hints

The package ships an empty `py.typed` marker ([PEP 561](https://peps.python.org/pep-0561/)) so type checkers treat `uthana` as providing inline types. Keep `src/uthana/py.typed` in the repo and in package data (`pyproject.toml`).

## Custom domain

If you use a custom GraphQL endpoint, its `create_character` mutation only needs to support `auto_rig_strip_namespace` or `auto_rig_feet_on_floor` when you set that option, even if you set it to `False`.

Use a different API host by passing `domain=`:

```python
uthana_client = Uthana("your-api-key", domain="custom.example.com")
```

## Support

- [Discord](https://discord.gg/X7p3QtMvg7) for community support
- [support@uthana.com](mailto:support@uthana.com) or Slack for priority support

## License

Apache 2.0

## Contributing

See [AGENTS.md](AGENTS.md) for code style, validation, testing, and review conventions.

### Delegated authentication

For integrations that obtain a scoped access token through account linking:

```python
client = Uthana(access_token=access_token, telemetry=False)
```

Supply either an API key or `access_token`. Existing API-key calls remain supported.
`access_token` also accepts an `httpx.Auth` implementation for integrations that refresh
credentials before requests. Use its asynchronous auth flow for asynchronous client methods;
synchronous helpers and initialization telemetry require a synchronous flow.
The client does not perform OAuth account linking or retry paid mutations automatically.

### Trial job limits

Organizations without a valid saved payment method may have up to four queued,
delayed, or running jobs per type, shared by every member. TTM and VTM have
separate limits; selecting two VTM models uses two VTM slots. Funds reserved for
pending generations also reduce the balance available for new work.

A submission rejected at the limit raises `UthanaError` with `status_code == 429`.
Its `response_data` contains the GraphQL error with `code="job_limit_exceeded"`.
Wait for an existing job to finish before submitting again. The client does not
retry automatically. Submit one generation per request: if a custom GraphQL
request contains several mutations, inspect every result before retrying it.

For server-side asset search, ordering, and cursor pagination, see [Find characters and motions](docs/pagination.md).
See [Jobs and download history](docs/jobs-and-motion-history.md) for known-job polling and download history.

See [Motion feedback](docs/motion-feedback.md) for readable votes, clearing and explicit favorites.
