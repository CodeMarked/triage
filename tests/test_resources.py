"""Resource path resolution."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import triage.resources as res
from triage.resources import icon_path, license_path, licenses_dir, notices_path, resource_dir


class TestResources:
    def test_dev_paths(self):
        d = resource_dir()
        assert d.is_dir()
        icon = icon_path()
        if icon is not None:
            assert icon.is_file()
        assert license_path() and license_path().is_file()
        assert notices_path() and notices_path().is_file()
        assert res.freeze_pins_path() and res.freeze_pins_path().is_file()
        assert licenses_dir() and licenses_dir().is_dir()

    def test_meipass_and_icon_fallback(self, tmp_path: Path):
        nested = tmp_path / "triage" / "resources"
        nested.mkdir(parents=True)
        with patch.object(res.sys, "_MEIPASS", str(tmp_path), create=True):
            assert res.resource_dir() == nested

        (tmp_path / "icon.png").write_bytes(b"x")
        with patch.object(res, "resource_dir", return_value=tmp_path):
            assert res.icon_path(prefer_ico=True) == tmp_path / "icon.png"
        empty = tmp_path / "empty"
        empty.mkdir()
        with patch.object(res, "resource_dir", return_value=empty):
            assert res.icon_path() is None
