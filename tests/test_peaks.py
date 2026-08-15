"""Peaks pack, unpack, and slice."""

from __future__ import annotations

import array
import struct

import pytest

from triage.peaks import (
    BIN_COUNT,
    pack_peaks_from_samples,
    slice_peaks,
    unpack_peaks,
)


class TestPackUnpack:
    def test_empty_samples_all_zeros(self):
        blob = pack_peaks_from_samples(array.array("h"), 4)
        mins, maxs = unpack_peaks(blob)
        assert mins == [0, 0, 0, 0]
        assert maxs == [0, 0, 0, 0]

    def test_roundtrip_constant_samples(self):
        samples = array.array("h", [0] * 100)
        blob = pack_peaks_from_samples(samples, 8)
        mins, maxs = unpack_peaks(blob)
        assert len(mins) == len(maxs) == 8
        assert all(m == 0 for m in mins)
        assert all(m == 0 for m in maxs)

    def test_full_scale_positive_and_negative(self):
        samples = array.array("h", [32767, -32768, 16384, -16384])
        blob = pack_peaks_from_samples(samples, 4)
        mins, maxs = unpack_peaks(blob)
        assert maxs[0] == 127
        assert mins[1] == -128
        assert maxs[2] == 63  # 16384*127//32767
        assert mins[3] == -64  # floor div toward -inf

    def test_default_bin_count(self):
        blob = pack_peaks_from_samples(array.array("h", [100] * 10), BIN_COUNT)
        mins, maxs = unpack_peaks(blob)
        assert len(mins) == BIN_COUNT

    def test_unpack_odd_length_raises(self):
        with pytest.raises(ValueError, match="even"):
            unpack_peaks(b"\x00")

    def test_unpack_empty(self):
        mins, maxs = unpack_peaks(b"")
        assert mins == [] and maxs == []


class TestSlicePeaks:
    def _blob(self, n: int = 10) -> bytes:
        pairs = []
        for i in range(n):
            pairs.extend((i, i + 1))
        return struct.pack(f"<{2 * n}b", *pairs)

    def test_full_window_preserves_length(self):
        blob = self._blob(8)
        out = slice_peaks(blob, 0.0, 1.0)
        assert len(out) == len(blob)

    def test_inverted_or_equal_frac_zeros(self):
        blob = self._blob(4)
        assert unpack_peaks(slice_peaks(blob, 0.5, 0.5)) == ([0, 0, 0, 0], [0, 0, 0, 0])
        assert unpack_peaks(slice_peaks(blob, 0.8, 0.2)) == ([0, 0, 0, 0], [0, 0, 0, 0])

    def test_frac_clamped_to_unit_interval(self):
        blob = self._blob(4)
        out = slice_peaks(blob, -1.0, 2.0)
        assert len(out) == len(blob)

    def test_empty_blob_passthrough(self):
        assert slice_peaks(b"", 0.0, 1.0) == b""

    def test_half_window_resamples_to_full_n(self):
        blob = self._blob(10)
        out = slice_peaks(blob, 0.0, 0.5)
        mins, maxs = unpack_peaks(out)
        assert len(mins) == 10
        assert max(mins) < 10
