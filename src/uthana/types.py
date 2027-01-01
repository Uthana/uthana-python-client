# (c) Copyright 2026 Uthana, Inc. All Rights Reserved

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypedDict

from .file_formats import MESH_HEADER_BYTES, detect_file_format

# -----------------------------------------------------------------------------
# Exceptions
# -----------------------------------------------------------------------------


class Error(Exception):
    """Base exception for Uthana API errors."""

    pass


class UthanaError(Error):
    """Raised when the API returns an error response."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        kind: Literal["http", "graphql", "invalid_response", "response_too_large", "uncertain"]
        | None = None,
        response_data: dict | None = None,
        response_truncated: bool | None = None,
    ):
        self.status_code = status_code
        self.message = message
        self.kind = kind
        self.response_data = response_data
        self.response_truncated = response_truncated
        super().__init__(f"Uthana API error {status_code}: {message}")


# -----------------------------------------------------------------------------
# Entity types (from queries: get, list)
# -----------------------------------------------------------------------------


class User(TypedDict, total=False):
    """User object from org.get_user."""

    id: str
    name: str | None
    email: str | None
    email_verified: bool | None


class Org(TypedDict, total=False):
    """Org object from org.get_org."""

    id: str
    name: str | None
    motion_download_secs_per_month: float | None
    motion_download_secs_per_month_remaining: float | None


class LedgerEntry(TypedDict, total=False):
    """One PAYG ledger row from org.get_ledger. USD amounts are decimal strings.

    ``type`` is ``debit`` (a charge; ``status`` ``failed`` marks a $0 failed
    generation), ``topup`` (a card payment), ``credit_grant`` (free credit) or
    ``adjustment`` (a signed staff correction). ``total_usd`` is unsigned for
    debits, top-ups and grants; read the direction from ``type``.

    For a debit, ``job_id`` holds the ID of the asset that was charged (a motion
    or character ID, despite the field name) and ``task_id`` holds the processing
    job ID when the charge ran as a job (pass it to ``jobs.get``). ``ref`` names
    the asset with its kind, such as ``motion:<id>`` or ``character:<id>``. A
    failed generation has no asset:
    ``job_id`` is empty, ``task_id`` is the failed job and ``ref`` is
    ``job_failed:<job id>``. Top-ups, credit grants and adjustments carry no job
    or asset; ``ref`` holds the payment or grant reference.
    """

    id: str
    created: str
    type: str
    total_usd: str
    balance_before: str | None
    balance_after: str | None
    job_id: str | None
    """Charged asset (motion or character) ID, not a job ID."""
    task_id: str | None
    """Processing job ID for a charge."""
    model: str | None
    model_version: str | None
    billing_unit: str | None
    quantity: float | None
    unit_price: str | None
    ref: str | None
    status: str | None


class Character(TypedDict, total=False):
    """Character object from characters.list or update_character (rename/delete/restore)."""

    id: str
    name: str | None
    org_id: str
    created: str | None
    updated: str | None
    deleted: str | None


class MotionFavorite(TypedDict):
    """The authenticated user's whole-motion favorite metadata.

    A record means the motion is favorited; ``Motion.favorite`` is None otherwise.
    ``motions.favorite(id)`` keeps it favorited even when called twice.
    ``motions.unfavorite(id)`` removes it; these calls do not toggle.
    """

    created: str | None
    updated: str | None


MotionRatingValue = Literal["like", "dislike"] | None


class MotionRating(TypedDict):
    """The authenticated user's whole-motion rating and timestamps.

    ``Motion.rating`` is None when the user has not rated the motion.
    """

    score: Literal[0, 1]
    created: str | None
    updated: str | None


class Motion(TypedDict, total=False):
    """Motion object from motions.list or update_motion (rename/delete/restore)."""

    id: str
    name: str | None
    created: str | None
    updated: str | None
    deleted: str | None
    assets: list[dict]
    org_id: str
    tags: dict[str, object] | list[str] | None
    favorite: MotionFavorite | None
    rating: MotionRating | None


AssetSource = Literal["all", "mine", "uthana"]
AssetOrder = Literal["created_desc", "created_asc", "name_asc", "name_desc"]


class CharacterPage(TypedDict):
    """One ordered page of characters; a null cursor marks the end."""

    items: list[Character]
    next_cursor: str | None


class MotionPage(TypedDict):
    """One ordered page of motions; a null cursor marks the end."""

    items: list[Motion]
    next_cursor: str | None


class _MotionDownloadFields(TypedDict):
    """One download-history entry; seconds are distinct from PAYG charges."""

    motion_id: str
    character_id: str
    secs: float


class MotionDownloadRecord(_MotionDownloadFields, total=False):
    created: str | None
    motion: Motion | None


class ShareLink(TypedDict):
    """Public viewer link from motions.share; preview_url opens without an account."""

    character_id: str
    motion_id: str
    start: float
    end: float
    preview_url: str
    png_url: str


class Job(TypedDict, total=False):
    """Job object from jobs.get, jobs.list, or vtm.create. Poll until status is FINISHED or FAILED.

    For video-to-motion, motion id is at result['result']['id'] when status is FINISHED.
    """

    id: str
    status: str
    method: str | None
    model: str | None
    created: str | None
    started: str | None
    ended: str | None
    result: dict | None


# -----------------------------------------------------------------------------
# Mutation result types
# -----------------------------------------------------------------------------


@dataclass
class TextToMotionResult:
    """Result of ttm.create or motions.bake_with_changes mutation."""

    character_id: str
    motion_id: str


@dataclass
class LibrarySearchResult:
    """Result of ttm.library_search: the best library match, copied into your organization.

    ``match_score`` is the cosine similarity between the prompt and the matched clip's
    description (higher is closer, 1.0 is identical), or None when the API does not report it.
    """

    character_id: str
    motion_id: str
    name: str | None
    match_score: float | None


@dataclass
class CreateCharacterResult:
    """Result of characters.create_from_file."""

    url: str
    character_id: str
    auto_rig_confidence: float | None = None
    message: str | None = None


@dataclass
class CharacterPreviewResult:
    """Intermediate result of characters.create_from_prompt when no on_previews_ready
    callback is provided. Pass to characters.generate_from_image to finalize the character."""

    character_id: str
    previews: list
    prompt: str


@dataclass
class CreateFromGeneratedImageResult:
    """Result of characters.create_from_prompt / characters.create_from_image (with callback where
    applicable), or characters.generate_from_image."""

    character: dict
    auto_rig_confidence: float | None = None


# Alias for vtm.create return type
VideoToMotionResult = Job


class VideoTrim(TypedDict, total=False):
    """One inclusive start and an exclusive end or length, in seconds or source frames."""

    start_seconds: float
    end_seconds: float
    duration_seconds: float
    start_frame: int
    end_frame: int
    frame_count: int


# -----------------------------------------------------------------------------
# Constants and literals
# -----------------------------------------------------------------------------


TtmModelType = Literal[
    "text-to-motion-1.0",
    "text-to-motion-2.0",
    "vqvae-v1",
    "diffusion-v2",
    "text-to-motion",
    "text-to-motion-bucmd",
]
TtmJobModelType = Literal[
    "text-to-motion-3.0", "text-to-motion-3.0-lite", "text-to-motion-3.0-mini"
]
VtmModelType = Literal[
    "video-to-motion-2.0", "video-to-motion-2.1", "video-to-motion-3.0", "video-to-motion-v2"
]
ModelType = Literal["auto"] | TtmModelType | TtmJobModelType | VtmModelType
OutputFormat = Literal["glb", "fbx", "bvh"]

DEFAULT_OUTPUT_FORMAT: OutputFormat = "glb"
RobotFormat = Literal["unitree_g1"]
DEFAULT_TIMEOUT = 120.0
SUPPORTED_VIDEO_FORMATS = frozenset({".mp4", ".mov", ".avi"})


@dataclass(frozen=True)
class UthanaCharacters:
    """Pre-built character IDs. Use these without uploading your own character."""

    tar: str = "cXi2eAP19XwQ"
    ava: str = "cmEE2fT4aSaC"
    manny: str = "c43tbGks3crJ"
    quinn: str = "czCjWEMtWxt8"
    y_bot: str = "cJM4ngRqXg83"


# -----------------------------------------------------------------------------
# Utilities
# -----------------------------------------------------------------------------


def detect_mesh_format(filepath: str) -> str | None:
    """Detect mesh format from file header. Returns 'glb', 'fbx', or None if unknown."""
    with open(filepath, "rb") as f:
        header = f.read(MESH_HEADER_BYTES)
    detected = detect_file_format(header)
    return detected if detected in {"glb", "fbx"} else None
