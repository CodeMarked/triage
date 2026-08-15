"""Media capability flags."""

from __future__ import annotations

import pytest

from triage.capabilities import MediaCapabilities, capabilities, media_capabilities
from tests.helpers import make_item


def _caps(**kwargs) -> MediaCapabilities:
    return capabilities(**kwargs)


class TestCaptionEarlyReturn:
    def test_caption_only_export_meta(self):
        c = _caps(media_kind="caption", role="sidecar")
        assert c == MediaCapabilities(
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

    def test_caption_ignores_role_extract_audio(self):
        assert _caps(
            media_kind="caption", role="source", extract_kind="av", has_audio=True
        ).export_meta


class TestVideoSource:
    def test_with_and_without_audio(self):
        with_a = _caps(media_kind="video", role="source", has_audio=True)
        assert with_a.play and with_a.peaks and with_a.pin and with_a.crop_av and with_a.crop_audio
        assert not with_a.encode_dnxhr and with_a.export_meta

        no_a = _caps(media_kind="video", role="source", has_audio=False)
        assert no_a.play and no_a.pin and no_a.crop_av
        assert not no_a.peaks and not no_a.crop_audio

    def test_unknown_audio_counts_as_present(self):
        assert _caps(media_kind="video", role="source", has_audio=None).peaks
        assert not _caps(media_kind="video", role="source", has_audio=0).peaks
        assert _caps(media_kind="video", role="source", has_audio=1).peaks


class TestAudioImageAttachment:
    def test_audio_source(self):
        c = _caps(media_kind="audio", role="source", has_audio=False)
        assert c.pin and c.crop_audio and not c.crop_av and not c.peaks

    def test_image_and_attachment(self):
        img = _caps(media_kind="image", role="source")
        assert img.preview_still and img.export_meta and not img.play
        att = _caps(media_kind="attachment", role="proxy")
        assert att.export_meta and not att.play and not att.pin
        assert not att.encode_dnxhr and not att.edl


class TestCropEncodeEdl:
    @pytest.mark.parametrize("extract,encode", [("av", True), ("audio", False), (None, False)])
    def test_encode_only_for_av_extract(self, extract, encode):
        c = _caps(media_kind="video", role="cropped", extract_kind=extract)
        assert c.encode_dnxhr is encode and c.edl is encode
        assert not c.pin

    def test_proxy_and_casefold(self):
        assert not _caps(media_kind="video", role="proxy", extract_kind="av").encode_dnxhr
        c = _caps(media_kind="VIDEO", role="SOURCE", extract_kind="AV", has_audio=1)
        assert c.play and c.pin and c.crop_av


class TestMediaCapabilitiesAdapter:
    def test_delegates_item_fields(self):
        item = make_item(
            media_kind="video",
            role="cropped",
            extract_kind="av",
            has_audio=1,
            parent_id=9,
            in_ms=0,
            out_ms=1000,
        )
        assert media_capabilities(item).encode_dnxhr is True
