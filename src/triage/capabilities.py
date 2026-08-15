"""Pure capability flags from media classification + probe hints.

UI and batch jobs should prefer these over ad-hoc crop_kind / has_audio checks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from triage.db import MediaItem


@dataclass(frozen=True)
class MediaCapabilities:
    play: bool
    peaks: bool
    pin: bool
    crop_av: bool
    crop_audio: bool
    encode_dnxhr: bool
    edl: bool
    preview_still: bool
    export_meta: bool


def _audio_present(has_audio: int | bool | None) -> bool:
    """Match historical UI: unknown (None) counts as present."""
    if isinstance(has_audio, bool):
        return has_audio
    return has_audio != 0


def capabilities(
    *,
    media_kind: str,
    role: str,
    extract_kind: str | None = None,
    has_audio: int | bool | None = None,
) -> MediaCapabilities:
    """Return capability booleans for a media row (or planned crop)."""
    kind = (media_kind or "").lower()
    role_l = (role or "").lower()
    extract = (extract_kind or "").lower() or None
    audio = _audio_present(has_audio)

    is_av_media = kind in ("video", "audio")
    is_image = kind == "image"
    is_caption = kind == "caption"
    is_source = role_l == "source"
    is_crop = role_l == "cropped"

    can_pin = is_source and kind in ("video", "audio")
    can_crop_av = can_pin and kind == "video"
    can_crop_audio = can_pin and (kind == "audio" or audio)
    can_encode = is_crop and extract == "av"
    can_edl = can_encode

    if is_caption:
        return MediaCapabilities(
            play=False,
            peaks=False,
            pin=False,
            crop_av=False,
            crop_audio=False,
            encode_dnxhr=False,
            edl=False,
            preview_still=False,
            export_meta=True,
        )

    if kind == "attachment" or role_l == "proxy":  # receipts: metadata only
        return MediaCapabilities(
            play=False,
            peaks=False,
            pin=False,
            crop_av=False,
            crop_audio=False,
            encode_dnxhr=False,
            edl=False,
            preview_still=False,
            export_meta=True,
        )

    return MediaCapabilities(
        play=is_av_media,
        peaks=is_av_media and audio,
        pin=can_pin,
        crop_av=can_crop_av,
        crop_audio=can_crop_audio,
        encode_dnxhr=can_encode,
        edl=can_edl,
        preview_still=is_image,
        export_meta=True,
    )


def media_capabilities(item: MediaItem) -> MediaCapabilities:
    return capabilities(
        media_kind=item.media_kind,
        role=item.role,
        extract_kind=item.extract_kind,
        has_audio=item.has_audio,
    )

