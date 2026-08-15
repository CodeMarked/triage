"""Shared fixtures for Triage unit tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from triage.db import Catalog, ProjectPaths, default_project_paths, ensure_project_layout
from tests.helpers import add_source, make_item

__all__ = ["add_source", "make_item", "catalog", "project_root", "project_paths"]


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    ensure_project_layout(tmp_path)
    return tmp_path


@pytest.fixture
def catalog(project_root: Path) -> Catalog:
    db = Catalog(project_root / "triage.db")
    db.set_paths(default_project_paths(project_root))
    yield db
    db.close()


@pytest.fixture
def project_paths(project_root: Path) -> ProjectPaths:
    return default_project_paths(project_root)
