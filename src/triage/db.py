"""SQLite catalog storage. Media files are never modified."""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

STATUSES = ("unreviewed", "hero", "keep", "skip")
SEGMENT_STATUSES = ("hero", "keep")
MEDIA_KINDS = ("video", "audio", "image", "caption", "attachment")
ROLES = ("source", "cropped", "proxy", "sidecar")
EXTRACT_KINDS = ("av", "audio")

# Processed is derived: a source with at least one crop child. Status is untouched,
# so skip (UI: Ignore) stays a creative reject.
_CROP_CHILD_COUNT_SQL = (
    "(SELECT COUNT(*) FROM media AS crop_child "
    "WHERE crop_child.parent_id = media.id AND crop_child.role = 'cropped')"
)
_PROCESSED_SQL = (
    "(parent_id IS NULL AND role = 'source' AND EXISTS ("
    "SELECT 1 FROM media AS crop_child "
    "WHERE crop_child.parent_id = media.id AND crop_child.role = 'cropped'))"
)
_HAS_DRAFT_CROPS_SQL = (
    "EXISTS (SELECT 1 FROM crop_selections AS draft "
    "WHERE draft.parent_id = media.id)"
)
_DRAFT_HAS_HERO_SQL = (
    "EXISTS (SELECT 1 FROM crop_selections AS draft "
    "WHERE draft.parent_id = media.id AND draft.status = 'hero')"
)
_DRAFT_HAS_KEEP_SQL = (
    "EXISTS (SELECT 1 FROM crop_selections AS draft "
    "WHERE draft.parent_id = media.id AND draft.status = 'keep')"
)
_HAS_RECEIPT_SQL = (
    "EXISTS (SELECT 1 FROM media AS rcpt "
    "WHERE rcpt.parent_id = media.id "
    "AND rcpt.media_kind = 'attachment' AND rcpt.role = 'proxy')"
)
# Encodable crops missing a receipt. Audio extracts never reach Resolve.
_UNSENT_CROP_SQL = (
    "role = 'cropped' AND status IN ('hero', 'keep') "
    "AND extract_kind = 'av' AND NOT " + _HAS_RECEIPT_SQL
)
_MEDIA_SELECT = (
    f"SELECT media.*, {_CROP_CHILD_COUNT_SQL} AS crop_child_count, "
    f"{_HAS_RECEIPT_SQL} AS has_receipt, "
    f"{_DRAFT_HAS_HERO_SQL} AS draft_hero, "
    f"{_DRAFT_HAS_KEEP_SQL} AS draft_keep FROM media"
)

_MEDIA_ORDER_BY: dict[str, str] = {
    # mtime, not ctime: Windows copies often stamp ctime as import time.
    "date_asc": """
        COALESCE(date_modified, date_created, 0) ASC,
        CASE WHEN parent_id IS NULL THEN 0 ELSE 1 END ASC,
        COALESCE(in_ms, 0) ASC,
        filename COLLATE NOCASE ASC,
        id ASC
    """,
    "date_desc": """
        COALESCE(date_modified, date_created, 0) DESC,
        CASE WHEN parent_id IS NULL THEN 0 ELSE 1 END ASC,
        COALESCE(in_ms, 0) ASC,
        filename COLLATE NOCASE ASC,
        id DESC
    """,
    "name_asc": "filename COLLATE NOCASE ASC, id ASC",
    "name_desc": "filename COLLATE NOCASE DESC, id DESC",
    "duration_asc": """
        COALESCE(duration_sec, 0) ASC,
        filename COLLATE NOCASE ASC,
        id ASC
    """,
    "duration_desc": """
        COALESCE(duration_sec, 0) DESC,
        filename COLLATE NOCASE DESC,
        id DESC
    """,
    "status_asc": """
        CASE status
            WHEN 'unreviewed' THEN 0
            WHEN 'hero' THEN 1
            WHEN 'keep' THEN 2
            WHEN 'skip' THEN 3
            ELSE 4
        END ASC,
        filename COLLATE NOCASE ASC,
        id ASC
    """,
    "status_desc": """
        CASE status
            WHEN 'unreviewed' THEN 0
            WHEN 'hero' THEN 1
            WHEN 'keep' THEN 2
            WHEN 'skip' THEN 3
            ELSE 4
        END DESC,
        filename COLLATE NOCASE DESC,
        id DESC
    """,
    "updated_desc": "updated_at DESC, id DESC",
    "updated_asc": "updated_at ASC, id ASC",
}
DEFAULT_MEDIA_ORDER = "date_asc"

SCHEMA_VERSION = 1  # on-disk catalog format; bump if the shape changes
META_SCHEMA_VERSION = "schema_version"

APPLICATION_ID = 0x54524941  # PRAGMA application_id: 'TRIA' big-endian

_MEDIA_REQUIRED_COLS = frozenset(
    {
        "media_kind",
        "role",
        "extract_kind",
        "video_codec",
        "audio_codec",
        "sample_rate",
        "audio_channels",
        "container",
        "linked_media_id",
        "original_id",
        "sync_offset_ms",
        "captured_at",
        "start_tc",
        "reel_name",
        "rotation",
    }
)


class CatalogError(Exception):
    """User-facing catalog open / identity / schema failure."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class MediaItem:
    id: int
    path: str
    filename: str
    file_size: int | None
    date_created: float | None
    date_modified: float | None
    duration_sec: float | None
    width: int | None
    height: int | None
    fps: float | None
    video_codec: str | None
    audio_codec: str | None
    has_audio: int | None
    status: str
    notes: str
    created_at: str
    updated_at: str
    media_kind: str = "video"
    role: str = "source"
    parent_id: int | None = None
    in_ms: int | None = None
    out_ms: int | None = None
    extract_kind: str | None = None
    sample_rate: int | None = None
    audio_channels: int | None = None
    container: str | None = None
    linked_media_id: int | None = None
    original_id: int | None = None
    sync_offset_ms: int | None = None
    captured_at: str | None = None
    start_tc: str | None = None
    reel_name: str | None = None
    rotation: int | None = None
    available: bool = True
    crop_child_count: int = 0  # derived; 0 when the query did not compute it
    has_receipt: bool = False  # DNxHR receipt on this crop; False if not computed
    draft_hero: bool = False  # source has at least one hero draft crop
    draft_keep: bool = False  # source has at least one keep draft crop

    @property
    def path_obj(self) -> Path:
        return Path(self.path)

    @property
    def is_segment(self) -> bool:
        if self.media_kind == "attachment" or self.role == "proxy":
            return False
        return self.role == "cropped" or self.parent_id is not None

    @property
    def is_source(self) -> bool:
        return self.role == "source" and self.parent_id is None

    @property
    def is_processed(self) -> bool:
        """A source that has produced crops. Independent of the user's rating."""
        return self.is_source and self.crop_child_count > 0

    @property
    def has_draft_crops(self) -> bool:
        """Unmaterialized crop selections still hang off this source."""
        return self.draft_hero or self.draft_keep

    def is_cropped_file(self, parent: MediaItem | None = None) -> bool:
        """True when this segment is a separate crop file (not a virtual window)."""
        if not self.is_segment:
            return False
        if self.extract_kind in EXTRACT_KINDS:
            return True
        if parent is not None and self.path.lower() != parent.path.lower():
            return True
        return False

    @property
    def segment_duration_sec(self) -> float | None:
        if self.in_ms is None or self.out_ms is None:
            return self.duration_sec
        return max(0.0, (self.out_ms - self.in_ms) / 1000.0)

    @property
    def display_name(self) -> str:
        if not self.is_segment:
            return self.filename
        tag = (
            " audio"
            if self.extract_kind == "audio"
            else " video"
            if self.extract_kind
            else ""
        )
        return f"{self.filename}  [{_fmt_ms(self.in_ms)}–{_fmt_ms(self.out_ms)}{tag}]"


@dataclass
class CroppedFileRecord:
    path: str
    filename: str
    in_ms: int
    out_ms: int
    status: str
    extract_kind: str
    file_size: int | None = None
    duration_sec: float | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    has_audio: int | None = None
    sample_rate: int | None = None
    audio_channels: int | None = None
    container: str | None = None


META_PATH_MEDIA = "paths.media"
META_PATH_SELECTS = "paths.selects"
META_PATH_ENCODE = "paths.encode"
META_AUDIO_CROP_FORMAT = "format.audio_crop"
META_ENCODE_PROFILE_HERO = "encode.profile.hero"
META_ENCODE_PROFILE_KEEP = "encode.profile.keep"

AUDIO_CROP_FORMATS = ("wav", "m4a")
DEFAULT_AUDIO_CROP_FORMAT = "wav"
ENCODE_PROFILE_KEYS = ("lb", "sq", "hq", "hqx")  # keep in sync with encoding.DNXHR_PROFILES
DEFAULT_ENCODE_PROFILE_BY_STATUS = {
    "hero": "hqx",
    "keep": "hq",
}

_PATH_META_KEYS_REQUIRED = (
    META_PATH_MEDIA,
    META_PATH_SELECTS,
    META_PATH_ENCODE,
)
_PATH_META_KEYS = _PATH_META_KEYS_REQUIRED


def normalize_audio_crop_format(value: str | None) -> str:
    """Return wav|m4a; unknown/empty → default wav."""
    raw = (value or "").strip().lower().lstrip(".")
    if raw in AUDIO_CROP_FORMATS:
        return raw
    return DEFAULT_AUDIO_CROP_FORMAT


def normalize_encode_profile_key(value: str | None, *, default: str) -> str:
    """Return lb|sq|hq|hqx; unknown/empty → default (must itself be a valid key)."""
    raw = (value or "").strip().lower()
    if raw in ENCODE_PROFILE_KEYS:
        return raw
    return default if default in ENCODE_PROFILE_KEYS else "hq"


@dataclass
class ProjectPaths:
    media: Path
    selects: Path
    encode: Path

    def is_complete(self) -> bool:
        return bool(
            str(self.media).strip()
            and str(self.selects).strip()
            and str(self.encode).strip()
        )


def default_project_paths(project_root: Path) -> ProjectPaths:
    """Standard layout under a project folder (or catalog parent).

    Linked media (``media/``) is referenced in place beside the catalog.
    Outputs live under ``export/`` so the project root stays readable.
    """
    root = Path(project_root)
    export = root / "export"
    return ProjectPaths(
        media=root / "media",
        selects=export / "selects",
        encode=export / "dnxhr",
    )


def ensure_project_layout(project_root: Path) -> Path:
    """Create project dirs + triage.db, seed default paths, return the db path."""
    root = Path(project_root)
    root.mkdir(parents=True, exist_ok=True)
    paths = default_project_paths(root)
    (root / "export").mkdir(parents=True, exist_ok=True)
    for d in (paths.media, paths.selects, paths.encode):
        d.mkdir(parents=True, exist_ok=True)
    db_path = root / "triage.db"
    catalog = Catalog(db_path)
    try:
        if not catalog.paths_complete():
            catalog.set_paths(paths)
    finally:
        catalog.close()
    _write_project_readme_if_missing(root)
    return db_path


_PROJECT_README = """Triage catalog folder
====================

Catalog: triage.db (format version 1). If a future Triage build uses a
different format, create a new catalog and re-add media.

Backup: File → Back up catalog while Triage is open (copies a checkpointed
triage.db into backups/). You can also copy triage.db manually after closing
Triage if you prefer.

Layout:
  media/              linked media (sources referenced in place — not copied)
  export/selects/     human handoff (crops, stills, whole hero/keep copies)
  export/dnxhr/       Encode (DNxHR) under hero/ and keep/
"""


def _write_project_readme_if_missing(project_root: Path) -> None:
    """Write README.txt once for new catalogs; never overwrite user edits."""
    readme = Path(project_root) / "README.txt"
    if readme.exists():
        return
    readme.write_text(_PROJECT_README, encoding="utf-8")


def apply_default_paths(catalog: "Catalog") -> ProjectPaths:
    """Ensure catalog has complete paths (defaults under the .db parent) and dirs exist."""
    existing = catalog.get_paths()
    if existing is not None and existing.is_complete():
        return existing
    paths = default_project_paths(catalog.db_path.parent)
    (catalog.db_path.parent / "export").mkdir(parents=True, exist_ok=True)
    for d in (paths.media, paths.selects, paths.encode):
        d.mkdir(parents=True, exist_ok=True)
    catalog.set_paths(paths)
    return paths


def _like_escape(value: str) -> str:
    """Escape LIKE wildcards so % and _ are literal."""
    return (
        value.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def _like_prefix(prefix: str) -> str:
    """Escape LIKE wildcards and append % for a prefix match."""
    return _like_escape(prefix) + "%"


def _like_contains(query: str) -> str:
    """Escape LIKE wildcards and wrap with % for a substring match."""
    return "%" + _like_escape(query) + "%"


def _fmt_ms(ms: int | None) -> str:
    if ms is None:
        return "?"
    s = max(0, int(ms) // 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


@dataclass
class CropSelection:
    """Unmaterialized crop range marked on a source clip."""

    in_ms: int
    out_ms: int
    status: str
    extract_kind: str
    sort_order: int = 0


_integrity_verified: set[str] = set()  # paths that already passed integrity_check this process


class Catalog:
    """SQLite catalog connection (WAL + busy_timeout).

    Multiple Catalog instances may open the same ``db_path`` (UI + workers).
    Prefer short-lived connections for background writers; reopen long-lived
    UI connections after scan/crop jobs. See ``triage.workers`` module docs.
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA busy_timeout = 30000")
            self._claim_or_reject_file()
            self._ensure_schema()
            self._assert_integrity()
        except Exception:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            raise

    def close(self) -> None:
        self._conn.close()

    def _application_id(self) -> int:
        row = self._conn.execute("PRAGMA application_id").fetchone()
        return int(row[0]) if row is not None else 0

    def _set_application_id(self) -> None:
        self._conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")

    def _table_names(self) -> set[str]:
        rows = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        return {str(r[0]) for r in rows}

    def _claim_or_reject_file(self) -> None:
        """Refuse non-Triage SQLite files; claim empty files as new catalogs."""
        app_id = self._application_id()
        if app_id == APPLICATION_ID:
            return

        tables = self._table_names()
        if not tables and app_id == 0:
            self._set_application_id()
            self._conn.commit()
            return

        raise CatalogError(
            f"Not a Triage database:\n{self.db_path}\n\n"
            "Open a Triage catalog (.db created by this app), or create a new catalog."
        )

    def _assert_integrity(self) -> None:
        """Refuse catalogs SQLite reports as corrupt.

        Runs once per process per db path — workers and UI reopens skip the
        full-database scan after the first successful check.
        """
        try:
            key = str(self.db_path.resolve())
        except OSError:
            key = str(self.db_path)
        if key in _integrity_verified:
            return
        row = self._conn.execute("PRAGMA integrity_check").fetchone()
        result = str(row[0]) if row is not None else "unknown"
        if result.lower() != "ok":
            raise CatalogError(
                f"Catalog failed integrity check:\n{self.db_path}\n\n"
                f"SQLite reported: {result}\n\n"
                "The file may be corrupt or an incomplete copy. Close Triage, "
                "restore a backup (copy .db and any .db-wal / .db-shm while the "
                "app is closed), or create a new catalog and re-add media."
            )
        _integrity_verified.add(key)

    def _column_names(self, table: str) -> set[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r[1]) for r in rows}

    def _ensure_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS media (
                id INTEGER PRIMARY KEY,
                path TEXT NOT NULL COLLATE NOCASE,
                filename TEXT NOT NULL,
                file_size INTEGER,
                date_created REAL,
                date_modified REAL,
                duration_sec REAL,
                width INTEGER,
                height INTEGER,
                fps REAL,
                video_codec TEXT,
                audio_codec TEXT,
                sample_rate INTEGER,
                audio_channels INTEGER,
                container TEXT,
                has_audio INTEGER,
                media_kind TEXT NOT NULL DEFAULT 'video'
                    CHECK (media_kind IN (
                        'video', 'audio', 'image', 'caption', 'attachment'
                    )),
                role TEXT NOT NULL DEFAULT 'source'
                    CHECK (role IN ('source', 'cropped', 'proxy', 'sidecar')),
                status TEXT NOT NULL DEFAULT 'unreviewed'
                    CHECK (status IN ('unreviewed', 'hero', 'keep', 'skip')),
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                parent_id INTEGER REFERENCES media(id) ON DELETE CASCADE,
                in_ms INTEGER,
                out_ms INTEGER,
                extract_kind TEXT
                    CHECK (extract_kind IS NULL OR extract_kind IN ('av', 'audio')),
                linked_media_id INTEGER REFERENCES media(id) ON DELETE SET NULL,
                original_id INTEGER REFERENCES media(id) ON DELETE SET NULL,
                sync_offset_ms INTEGER,
                captured_at TEXT,
                start_tc TEXT,
                reel_name TEXT,
                rotation INTEGER
            );

            CREATE TABLE IF NOT EXISTS media_peaks (
                path TEXT PRIMARY KEY COLLATE NOCASE,
                file_size INTEGER,
                date_modified REAL,
                bin_count INTEGER NOT NULL,
                peaks BLOB NOT NULL,
                generated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS crop_selections (
                id INTEGER PRIMARY KEY,
                parent_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
                in_ms INTEGER NOT NULL,
                out_ms INTEGER NOT NULL,
                status TEXT NOT NULL
                    CHECK (status IN ('hero', 'keep')),
                extract_kind TEXT NOT NULL
                    CHECK (extract_kind IN ('av', 'audio')),
                sort_order INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        self._conn.commit()
        self._assert_schema()
        self._conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_media_status ON media(status);
            CREATE INDEX IF NOT EXISTS idx_media_date ON media(date_created, date_modified);
            CREATE INDEX IF NOT EXISTS idx_media_filename ON media(filename);
            CREATE INDEX IF NOT EXISTS idx_media_path ON media(path);
            CREATE INDEX IF NOT EXISTS idx_media_parent ON media(parent_id);
            CREATE INDEX IF NOT EXISTS idx_media_kind_role ON media(media_kind, role);

            CREATE UNIQUE INDEX IF NOT EXISTS idx_media_source_path
            ON media(path) WHERE parent_id IS NULL;

            CREATE UNIQUE INDEX IF NOT EXISTS idx_media_segment_range
            ON media(parent_id, in_ms, out_ms, IFNULL(extract_kind, ''))
            WHERE parent_id IS NOT NULL;

            CREATE INDEX IF NOT EXISTS idx_crop_selections_parent
            ON crop_selections(parent_id);
            """
        )
        self._conn.commit()

    def _schema_version(self) -> int:
        raw = self.get_meta(META_SCHEMA_VERSION)
        if raw is None:
            return 0
        try:
            return int(raw)
        except ValueError:
            return 0

    def _assert_schema(self) -> None:
        """Require this app's catalog columns; write schema_version on new files."""
        version = self._schema_version()
        media_cols = (
            self._column_names("media") if "media" in self._table_names() else set()
        )
        draft_cols = (
            self._column_names("crop_selections")
            if "crop_selections" in self._table_names()
            else set()
        )
        compatible = _MEDIA_REQUIRED_COLS.issubset(media_cols) and (
            "extract_kind" in draft_cols
        )

        if not compatible:
            raise CatalogError(
                f"This file is not a Triage catalog (format "
                f"{SCHEMA_VERSION}):\n{self.db_path}\n\n"
                "Create a new catalog in Triage."
            )

        if version == 0:
            self._set_application_id()
            self.set_meta(META_SCHEMA_VERSION, str(SCHEMA_VERSION))
            return

        if version != SCHEMA_VERSION:
            raise CatalogError(
                f"Catalog format {version} does not match this app "
                f"(format {SCHEMA_VERSION}):\n{self.db_path}\n\n"
                "Create a new catalog. Triage does not convert catalogs."
            )

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO meta(key, value) VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        self._conn.commit()

    def get_paths(self) -> ProjectPaths | None:
        values = {k: self.get_meta(k) for k in _PATH_META_KEYS_REQUIRED}
        if any(v is None or not str(v).strip() for v in values.values()):
            return None
        return ProjectPaths(
            media=Path(values[META_PATH_MEDIA]),  # type: ignore[arg-type]
            selects=Path(values[META_PATH_SELECTS]),  # type: ignore[arg-type]
            encode=Path(values[META_PATH_ENCODE]),  # type: ignore[arg-type]
        )

    def set_paths(self, paths: ProjectPaths) -> None:
        self.set_meta(META_PATH_MEDIA, str(paths.media))
        self.set_meta(META_PATH_SELECTS, str(paths.selects))
        self.set_meta(META_PATH_ENCODE, str(paths.encode))

    def paths_complete(self) -> bool:
        paths = self.get_paths()
        return paths is not None and paths.is_complete()

    def get_audio_crop_format(self) -> str:
        """Project audio crop/output container: wav | m4a (default wav)."""
        return normalize_audio_crop_format(self.get_meta(META_AUDIO_CROP_FORMAT))

    def set_audio_crop_format(self, fmt: str) -> None:
        self.set_meta(META_AUDIO_CROP_FORMAT, normalize_audio_crop_format(fmt))

    def get_encode_profiles(self) -> dict[str, str]:
        """DNxHR profile keys for hero/keep (lb|sq|hq|hqx)."""
        return {
            "hero": normalize_encode_profile_key(
                self.get_meta(META_ENCODE_PROFILE_HERO),
                default=DEFAULT_ENCODE_PROFILE_BY_STATUS["hero"],
            ),
            "keep": normalize_encode_profile_key(
                self.get_meta(META_ENCODE_PROFILE_KEEP),
                default=DEFAULT_ENCODE_PROFILE_BY_STATUS["keep"],
            ),
        }

    def set_encode_profiles(self, *, hero: str, keep: str) -> None:
        self.set_meta(
            META_ENCODE_PROFILE_HERO,
            normalize_encode_profile_key(
                hero, default=DEFAULT_ENCODE_PROFILE_BY_STATUS["hero"]
            ),
        )
        self.set_meta(
            META_ENCODE_PROFILE_KEEP,
            normalize_encode_profile_key(
                keep, default=DEFAULT_ENCODE_PROFILE_BY_STATUS["keep"]
            ),
        )

    def add_or_update_file(
        self,
        path: Path,
        *,
        file_size: int | None = None,
        date_created: float | None = None,
        date_modified: float | None = None,
        duration_sec: float | None = None,
        width: int | None = None,
        height: int | None = None,
        fps: float | None = None,
        video_codec: str | None = None,
        audio_codec: str | None = None,
        sample_rate: int | None = None,
        audio_channels: int | None = None,
        container: str | None = None,
        has_audio: bool | None = None,
        media_kind: str = "video",
        role: str | None = None,
        linked_media_id: int | None = None,
        refresh_tech: bool = True,
        commit: bool = True,
    ) -> tuple[int, bool]:
        """Insert or refresh a top-level media row. Returns (id, inserted).

        Captions use role=sidecar; other kinds default to source. Role and
        linked_media_id are preserved on refresh unless explicitly passed.

        When ``commit`` is False the caller owns the transaction (batch scan).
        """
        if media_kind not in MEDIA_KINDS:
            raise ValueError(f"Invalid media_kind: {media_kind}")
        if role is None:
            role = "sidecar" if media_kind == "caption" else "source"
        if role not in ROLES:
            raise ValueError(f"Invalid role: {role}")
        path = path.resolve()
        path_str = str(path)
        filename = path.name
        now = _utc_now()
        existing = self._conn.execute(
            """
            SELECT id, status, notes, role, linked_media_id FROM media
            WHERE path = ? COLLATE NOCASE AND parent_id IS NULL
            """,
            (path_str,),
        ).fetchone()

        if existing is None:
            cur = self._conn.execute(
                """
                INSERT INTO media (
                    path, filename, file_size, date_created, date_modified,
                    duration_sec, width, height, fps,
                    video_codec, audio_codec, sample_rate, audio_channels, container,
                    has_audio, media_kind, role, linked_media_id,
                    status, notes, created_at, updated_at,
                    parent_id, in_ms, out_ms, extract_kind
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    'unreviewed', '', ?, ?,
                    NULL, NULL, NULL, NULL
                )
                """,
                (
                    path_str,
                    filename,
                    file_size,
                    date_created,
                    date_modified,
                    duration_sec,
                    width,
                    height,
                    fps,
                    video_codec,
                    audio_codec,
                    sample_rate,
                    audio_channels,
                    container,
                    None if has_audio is None else int(has_audio),
                    media_kind,
                    role,
                    linked_media_id,
                    now,
                    now,
                ),
            )
            if commit:
                self._conn.commit()
            return int(cur.lastrowid), True

        if refresh_tech:
            keep_role = role if role is not None else (
                str(existing["role"]) if existing["role"] else "source"
            )
            if media_kind == "caption":
                keep_role = "sidecar"
            keep_link = (
                linked_media_id
                if linked_media_id is not None
                else existing["linked_media_id"]
            )
            if media_kind == "audio":
                self._conn.execute(
                    """
                    UPDATE media SET
                        filename = ?,
                        file_size = ?,
                        date_created = ?,
                        date_modified = ?,
                        duration_sec = COALESCE(?, duration_sec),
                        width = NULL,
                        height = NULL,
                        fps = NULL,
                        video_codec = NULL,
                        audio_codec = COALESCE(?, audio_codec),
                        sample_rate = COALESCE(?, sample_rate),
                        audio_channels = COALESCE(?, audio_channels),
                        container = COALESCE(?, container),
                        has_audio = COALESCE(?, has_audio),
                        media_kind = COALESCE(?, media_kind),
                        role = ?,
                        linked_media_id = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        filename,
                        file_size,
                        date_created,
                        date_modified,
                        duration_sec,
                        audio_codec,
                        sample_rate,
                        audio_channels,
                        container,
                        None if has_audio is None else int(has_audio),
                        media_kind,
                        keep_role,
                        keep_link,
                        now,
                        existing["id"],
                    ),
                )
            elif media_kind == "image":
                self._conn.execute(
                    """
                    UPDATE media SET
                        filename = ?,
                        file_size = ?,
                        date_created = ?,
                        date_modified = ?,
                        duration_sec = NULL,
                        width = COALESCE(?, width),
                        height = COALESCE(?, height),
                        fps = NULL,
                        video_codec = COALESCE(?, video_codec),
                        audio_codec = NULL,
                        sample_rate = NULL,
                        audio_channels = NULL,
                        container = COALESCE(?, container),
                        has_audio = 0,
                        media_kind = 'image',
                        role = ?,
                        linked_media_id = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        filename,
                        file_size,
                        date_created,
                        date_modified,
                        width,
                        height,
                        video_codec,
                        container,
                        keep_role,
                        keep_link,
                        now,
                        existing["id"],
                    ),
                )
            elif media_kind == "caption":
                self._conn.execute(
                    """
                    UPDATE media SET
                        filename = ?,
                        file_size = ?,
                        date_created = ?,
                        date_modified = ?,
                        duration_sec = COALESCE(?, duration_sec),
                        width = NULL,
                        height = NULL,
                        fps = NULL,
                        video_codec = NULL,
                        audio_codec = NULL,
                        sample_rate = NULL,
                        audio_channels = NULL,
                        container = COALESCE(?, container),
                        has_audio = 0,
                        media_kind = 'caption',
                        role = 'sidecar',
                        linked_media_id = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        filename,
                        file_size,
                        date_created,
                        date_modified,
                        duration_sec,
                        container,
                        keep_link,
                        now,
                        existing["id"],
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE media SET
                        filename = ?,
                        file_size = ?,
                        date_created = ?,
                        date_modified = ?,
                        duration_sec = COALESCE(?, duration_sec),
                        width = COALESCE(?, width),
                        height = COALESCE(?, height),
                        fps = COALESCE(?, fps),
                        video_codec = COALESCE(?, video_codec),
                        audio_codec = COALESCE(?, audio_codec),
                        sample_rate = COALESCE(?, sample_rate),
                        audio_channels = COALESCE(?, audio_channels),
                        container = COALESCE(?, container),
                        has_audio = COALESCE(?, has_audio),
                        media_kind = COALESCE(?, media_kind),
                        role = ?,
                        linked_media_id = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        filename,
                        file_size,
                        date_created,
                        date_modified,
                        duration_sec,
                        width,
                        height,
                        fps,
                        video_codec,
                        audio_codec,
                        sample_rate,
                        audio_channels,
                        container,
                        None if has_audio is None else int(has_audio),
                        media_kind,
                        keep_role,
                        keep_link,
                        now,
                        existing["id"],
                    ),
                )
            if commit:
                self._conn.commit()
        return int(existing["id"]), False

    def commit(self) -> None:
        """Commit the current transaction (for batched writers)."""
        self._conn.commit()

    def set_linked_media_id(
        self, media_id: int, linked_media_id: int | None
    ) -> None:
        """Point a sidecar (or other row) at a linked A/V clip; None clears."""
        if linked_media_id is not None:
            if int(linked_media_id) == int(media_id):
                raise ValueError("Cannot link media to itself")
            target = self.get(linked_media_id)
            if target is None:
                raise ValueError(f"Linked media {linked_media_id} not found")
        self._conn.execute(
            """
            UPDATE media SET linked_media_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (linked_media_id, _utc_now(), media_id),
        )
        self._conn.commit()

    def sidecars_for(self, linked_media_id: int) -> list[MediaItem]:
        """Caption (and other) sidecars linked to this media id."""
        rows = self._conn.execute(
            """
            SELECT * FROM media
            WHERE linked_media_id = ?
            ORDER BY filename COLLATE NOCASE ASC, id ASC
            """,
            (linked_media_id,),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def captions_for(self, linked_media_id: int) -> list[MediaItem]:
        rows = self._conn.execute(
            """
            SELECT * FROM media
            WHERE linked_media_id = ?
              AND media_kind = 'caption'
            ORDER BY filename COLLATE NOCASE ASC, id ASC
            """,
            (linked_media_id,),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def find_link_candidates(
        self,
        *,
        stem: str,
        prefer_dir: Path | str | None = None,
        kinds: Sequence[str] = ("video", "audio"),
    ) -> list[MediaItem]:
        """Source A/V rows whose filename stem matches (case-insensitive).

        Uses SQL ``lower(filename) LIKE lower(stem) || '.%'`` (with LIKE
        escaping) as a prefilter, then exact ``Path.stem`` equality in Python
        so multi-dot names (e.g. stem ``a.b`` vs ``a.b.c.mp4``) stay correct
        without a schema ``stem`` column.
        """
        stem_l = stem.lower()
        kind_list = [k for k in kinds if k in MEDIA_KINDS]
        if not kind_list:
            return []
        placeholders = ",".join("?" for _ in kind_list)
        like_pat = _like_escape(stem_l) + ".%"
        rows = self._conn.execute(
            f"""
            SELECT * FROM media
            WHERE parent_id IS NULL
              AND media_kind IN ({placeholders})
              AND role = 'source'
              AND lower(filename) LIKE ? ESCAPE '\\'
            ORDER BY filename COLLATE NOCASE ASC, id ASC
            """,
            [*kind_list, like_pat],
        ).fetchall()
        matches = [
            self._row_to_item(r)
            for r in rows
            if Path(str(r["filename"])).stem.lower() == stem_l
        ]
        if prefer_dir is not None and len(matches) > 1:
            try:
                prefer = str(Path(prefer_dir).resolve()).lower()
            except OSError:
                prefer = str(Path(prefer_dir)).lower()
            same_dir = [
                m
                for m in matches
                if str(Path(m.path).parent).lower() == prefer
            ]
            if same_dir:
                return same_dir
        return matches

    def auto_link_caption(self, caption_id: int) -> int | None:
        """Stem-match link when unambiguous. Returns linked id or None.

        Leaves linked_media_id unchanged when already set, or when zero/multiple
        candidates (UI can offer Link to clip…).
        """
        item = self.get(caption_id)
        if item is None or item.media_kind != "caption":
            return None
        if item.linked_media_id is not None:
            return item.linked_media_id
        candidates = self.find_link_candidates(
            stem=Path(item.filename).stem,
            prefer_dir=Path(item.path).parent,
        )
        if len(candidates) != 1:
            return None
        linked_id = candidates[0].id
        self.set_linked_media_id(caption_id, linked_id)
        return linked_id

    def link_unlinked_captions(self) -> int:
        """Auto-link every caption still missing linked_media_id. Returns link count."""
        rows = self._conn.execute(
            """
            SELECT id FROM media
            WHERE media_kind = 'caption'
              AND parent_id IS NULL
              AND linked_media_id IS NULL
            """
        ).fetchall()
        linked = 0
        for row in rows:
            if self.auto_link_caption(int(row["id"])) is not None:
                linked += 1
        return linked

    def linkable_sources(self) -> list[MediaItem]:
        """Video/audio sources suitable as caption link targets."""
        rows = self._conn.execute(
            """
            SELECT * FROM media
            WHERE parent_id IS NULL
              AND role = 'source'
              AND media_kind IN ('video', 'audio')
            ORDER BY filename COLLATE NOCASE ASC, id ASC
            """
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def set_status(self, media_id: int, status: str) -> None:
        if status not in STATUSES:
            raise ValueError(f"Invalid status: {status}")
        self._conn.execute(
            "UPDATE media SET status = ?, updated_at = ? WHERE id = ?",
            (status, _utc_now(), media_id),
        )
        self._conn.commit()

    def set_status_many(self, media_ids: Sequence[int], status: str) -> int:
        """Rate several clips in one transaction. Returns rows updated.

        Multi-select rating must be all-or-nothing: a partial commit would
        leave the filmstrip showing ratings the catalog does not have.
        """
        if status not in STATUSES:
            raise ValueError(f"Invalid status: {status}")
        ids = list(dict.fromkeys(int(mid) for mid in media_ids))
        if not ids:
            return 0
        now = _utc_now()
        try:
            cur = self._conn.executemany(
                "UPDATE media SET status = ?, updated_at = ? WHERE id = ?",
                [(status, now, mid) for mid in ids],
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return max(0, int(cur.rowcount))

    def backup_to(self, dest: Path | None = None) -> Path:
        """Checkpoint WAL and copy the catalog to ``backups/<name>-<ts>.db``.

        Safe while the app is running. Returns the backup file path.
        """
        project_root = self.db_path.parent
        backups_dir = project_root / "backups"
        backups_dir.mkdir(parents=True, exist_ok=True)
        if dest is None:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            dest = backups_dir / f"{project_root.name}-{stamp}.db"
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copy2(self.db_path, dest)
        return dest

    def reset_triage(self) -> dict[str, int]:
        """Reset all ratings to unreviewed and wipe draft crops.

        Does not delete media rows, peaks, or files on disk. Materialized crop
        catalog rows remain (their status is reset with everything else).
        Returns ``{"statuses": n, "drafts": n}``.
        """
        now = _utc_now()
        try:
            cur_status = self._conn.execute(
                """
                UPDATE media SET status = 'unreviewed', updated_at = ?
                WHERE status != 'unreviewed'
                """,
                (now,),
            )
            cur_drafts = self._conn.execute("DELETE FROM crop_selections")
            self._conn.commit()
            return {
                "statuses": int(cur_status.rowcount),
                "drafts": int(cur_drafts.rowcount),
            }
        except Exception:
            self._conn.rollback()
            raise

    def set_notes(self, media_id: int, notes: str) -> None:
        self._conn.execute(
            "UPDATE media SET notes = ?, updated_at = ? WHERE id = ?",
            (notes, _utc_now(), media_id),
        )
        self._conn.commit()

    def get(self, media_id: int) -> MediaItem | None:
        row = self._conn.execute(
            f"{_MEDIA_SELECT} WHERE id = ?", (media_id,)
        ).fetchone()
        return self._row_to_item(row) if row else None

    def list_media(
        self,
        *,
        statuses: Sequence[str] | None = None,
        hide_skip: bool = False,
        unreviewed_only: bool = False,
        search: str = "",
        segments_only: bool = False,
        media_kinds: Sequence[str] | None = None,
        hide_processed: bool = False,
        processed_only: bool = False,
        without_receipts: bool = False,
        order_by: str = DEFAULT_MEDIA_ORDER,
    ) -> list[MediaItem]:
        """List media rows.

        ``hide_skip`` filters clips rated Ignore, except sources that still
        have draft crops (those stay visible until export materializes them).
        ``hide_processed`` filters the derived processed set (sources with
        crop children). They are independent axes — a source can be either,
        both, or neither. ``without_receipts`` narrows to encodable crops
        still missing a Resolve receipt, so a re-run can pick up where the
        last handoff stopped.
        """
        clauses: list[str] = []
        params: list[object] = []

        if unreviewed_only:
            clauses.append("status = 'unreviewed'")
        elif statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        elif hide_skip:
            # Ignored sources with drafts stay until crops exist as stack rows.
            clauses.append(f"(status != 'skip' OR {_HAS_DRAFT_CROPS_SQL})")

        if processed_only:
            clauses.append(_PROCESSED_SQL)
        elif hide_processed:
            clauses.append(f"NOT {_PROCESSED_SQL}")

        if segments_only:
            clauses.append("parent_id IS NOT NULL")
            clauses.append("media_kind != 'attachment'")
            clauses.append("role = 'cropped'")

        if without_receipts:
            clauses.append(f"({_UNSENT_CROP_SQL})")

        if media_kinds:
            kinds = [k for k in media_kinds if k in MEDIA_KINDS]
            if kinds:
                placeholders = ",".join("?" for _ in kinds)
                clauses.append(f"media_kind IN ({placeholders})")
                params.extend(kinds)
        else:
            clauses.append("media_kind != 'attachment'")  # receipts are not stack items

        q = search.strip()
        if q:
            clauses.append(
                "(filename LIKE ? ESCAPE '\\' OR notes LIKE ? ESCAPE '\\' "
                "OR path LIKE ? ESCAPE '\\')"
            )
            like = _like_contains(q)
            params.extend([like, like, like])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order_sql = _MEDIA_ORDER_BY.get(order_by, _MEDIA_ORDER_BY[DEFAULT_MEDIA_ORDER])
        rows = self._conn.execute(
            f"""
            {_MEDIA_SELECT}
            {where}
            ORDER BY {order_sql}
            """,
            params,
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def children_of(self, parent_id: int) -> list[MediaItem]:
        """Crop children of a source (excludes Resolve receipt attachments)."""
        rows = self._conn.execute(
            """
            SELECT * FROM media
            WHERE parent_id = ?
              AND media_kind != 'attachment'
            ORDER BY in_ms ASC, id ASC
            """,
            (parent_id,),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def resolve_receipts_for(self, parent_id: int) -> list[MediaItem]:
        """DNxHR handoff receipt rows linked to a crop (or other parent)."""
        rows = self._conn.execute(
            """
            SELECT * FROM media
            WHERE parent_id = ?
              AND media_kind = 'attachment'
              AND role = 'proxy'
            ORDER BY updated_at DESC, id DESC
            """,
            (parent_id,),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def add_resolve_receipt(
        self,
        parent_crop_id: int,
        dest: Path,
        *,
        status: str,
    ) -> int:
        """Insert or refresh a Resolve DNxHR receipt for a crop. One per crop."""
        parent = self.get(parent_crop_id)
        if parent is None:
            raise ValueError(f"Parent {parent_crop_id} not found")
        if not parent.is_segment:
            raise ValueError("Resolve receipts attach to crop segments only")
        if status not in SEGMENT_STATUSES:
            raise ValueError(f"Invalid status: {status}")

        raw = Path(dest)
        try:
            path_str = str(raw.resolve())
        except OSError:
            path_str = str(raw)
        filename = raw.name
        file_size = None
        if raw.is_file():
            try:
                file_size = raw.stat().st_size
            except OSError:
                file_size = None
        now = _utc_now()
        notes = "Resolve DNxHR handoff"
        try:
            self._conn.execute(  # one receipt per crop; refresh on re-export
                """
                DELETE FROM media
                WHERE parent_id = ?
                  AND media_kind = 'attachment'
                  AND role = 'proxy'
                """,
                (parent_crop_id,),
            )
            cur = self._conn.execute(
                """
                INSERT INTO media (
                    path, filename, file_size, date_created, date_modified,
                    duration_sec, width, height, fps,
                    video_codec, audio_codec, sample_rate, audio_channels, container,
                    has_audio, media_kind, role,
                    status, notes, created_at, updated_at,
                    parent_id, in_ms, out_ms, extract_kind
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, 'attachment', 'proxy',
                    ?, ?, ?, ?,
                    ?, ?, ?, NULL
                )
                """,
                (
                    path_str,
                    filename,
                    file_size,
                    parent.date_created,
                    parent.date_modified,
                    parent.duration_sec,
                    parent.width,
                    parent.height,
                    parent.fps,
                    "dnxhd",
                    "pcm_s24le",
                    parent.sample_rate,
                    parent.audio_channels,
                    "mov",
                    parent.has_audio,
                    status,
                    notes,
                    now,
                    now,
                    parent_crop_id,
                    parent.in_ms,
                    parent.out_ms,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)
        except Exception:
            self._conn.rollback()
            raise

    def add_cropped_files(
        self,
        parent_id: int,
        crops: Sequence[CroppedFileRecord],
    ) -> list[int]:
        """Insert crop file rows. Parent rating untouched. Originals untouched."""
        if not crops:
            raise ValueError("No crops to add")
        return [self.add_cropped_file(parent_id, crop) for crop in crops]

    def add_cropped_file(
        self,
        parent_id: int,
        crop: CroppedFileRecord,
    ) -> int:
        """Insert one crop file row. Replaces same-range row if present.

        The parent's status is never touched: having crop children is what makes
        a source *processed*, and that is derived on read. Only the user sets
        'skip' (UI: Ignore).
        """
        parent = self.get(parent_id)
        if parent is None:
            raise ValueError(f"Parent {parent_id} not found")
        if parent.is_segment:
            raise ValueError("Cannot crop a segment; mark crop ranges on the source")
        if crop.status not in SEGMENT_STATUSES:
            raise ValueError(f"Invalid status: {crop.status}")
        if crop.extract_kind not in EXTRACT_KINDS:
            raise ValueError(f"Invalid extract_kind: {crop.extract_kind}")

        a, b = int(crop.in_ms), int(crop.out_ms)
        if b < a:
            a, b = b, a
        dur = crop.duration_sec
        if dur is None:
            dur = (b - a) / 1000.0
        is_av = crop.extract_kind == "av"
        media_kind = "video" if is_av else "audio"
        width = crop.width if is_av else None
        height = crop.height if is_av else None
        fps = crop.fps if is_av else None
        has_audio = (
            crop.has_audio
            if crop.has_audio is not None
            else (1 if crop.extract_kind == "audio" else parent.has_audio)
        )
        video_codec = crop.video_codec if is_av else None
        if video_codec is None and is_av:
            video_codec = parent.video_codec
        audio_codec = crop.audio_codec
        if audio_codec is None:
            audio_codec = parent.audio_codec
        sample_rate = crop.sample_rate
        if sample_rate is None:
            sample_rate = parent.sample_rate
        audio_channels = crop.audio_channels
        if audio_channels is None:
            audio_channels = parent.audio_channels
        container = crop.container
        if container is None:
            container = "mov" if is_av else self.get_audio_crop_format()
        now = _utc_now()
        try:
            self._conn.execute(  # replace same-range row (re-crop / overwrite)
                """
                DELETE FROM media
                WHERE parent_id = ?
                  AND in_ms = ?
                  AND out_ms = ?
                  AND IFNULL(extract_kind, '') = ?
                """,
                (parent_id, a, b, crop.extract_kind or ""),
            )
            cur = self._conn.execute(
                """
                INSERT INTO media (
                    path, filename, file_size, date_created, date_modified,
                    duration_sec, width, height, fps,
                    video_codec, audio_codec, sample_rate, audio_channels, container,
                    has_audio, media_kind, role,
                    status, notes, created_at, updated_at,
                    parent_id, in_ms, out_ms, extract_kind
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, 'cropped',
                    ?, '', ?, ?,
                    ?, ?, ?, ?
                )
                """,
                (
                    crop.path,
                    crop.filename,
                    crop.file_size,
                    parent.date_created,
                    parent.date_modified,
                    dur,
                    width if width is not None else (parent.width if is_av else None),
                    height
                    if height is not None
                    else (parent.height if is_av else None),
                    fps if fps is not None else (parent.fps if is_av else None),
                    video_codec,
                    audio_codec,
                    sample_rate,
                    audio_channels,
                    container,
                    has_audio,
                    media_kind,
                    crop.status,
                    now,
                    now,
                    parent_id,
                    a,
                    b,
                    crop.extract_kind,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)
        except Exception:
            self._conn.rollback()
            raise

    def has_media_path(self, path: str | Path) -> bool:
        """True if any media row references this filesystem path."""
        raw = Path(path)
        try:
            path_str = str(raw.resolve())
        except OSError:
            path_str = str(raw)
        row = self._conn.execute(
            "SELECT 1 FROM media WHERE path = ? COLLATE NOCASE LIMIT 1",
            (path_str,),
        ).fetchone()
        return row is not None

    def source_unchanged(self, path: Path | str) -> bool:
        """True when a top-level row already matches on-disk size and mtime.

        Used by scan to skip ffprobe on re-import of unchanged files.
        """
        raw = Path(path)
        try:
            path_str = str(raw.resolve())
            stat = raw.stat()
        except OSError:
            return False
        row = self._conn.execute(
            """
            SELECT file_size, date_modified FROM media
            WHERE path = ? COLLATE NOCASE AND parent_id IS NULL
            """,
            (path_str,),
        ).fetchone()
        if row is None:
            alt = str(raw)
            if alt != path_str:
                row = self._conn.execute(
                    """
                    SELECT file_size, date_modified FROM media
                    WHERE path = ? COLLATE NOCASE AND parent_id IS NULL
                    """,
                    (alt,),
                ).fetchone()
        if row is None:
            return False
        db_size = row["file_size"]
        db_mtime = row["date_modified"]
        if db_size is None or db_mtime is None:
            return False
        try:
            return int(db_size) == int(stat.st_size) and float(db_mtime) == float(
                stat.st_mtime
            )
        except (TypeError, ValueError):
            return False

    def delete_media(self, ids: Sequence[int]) -> int:
        """Delete media rows by id. CASCADE removes drafts/children; peaks cleaned up."""
        id_list = [int(i) for i in ids]
        if not id_list:
            return 0
        try:
            placeholders = ",".join("?" for _ in id_list)
            path_rows = self._conn.execute(  # include children CASCADE will remove
                f"""
                SELECT path FROM media
                WHERE id IN ({placeholders})
                   OR parent_id IN ({placeholders})
                """,
                id_list + id_list,
            ).fetchall()
            paths = {str(r["path"]) for r in path_rows}
            self._conn.execute(
                f"DELETE FROM media WHERE id IN ({placeholders})",
                id_list,
            )
            for path in paths:
                self._conn.execute(
                    "DELETE FROM media_peaks WHERE path = ? COLLATE NOCASE", (path,)
                )
            self._conn.commit()
            return len(id_list)
        except Exception:
            self._conn.rollback()
            raise

    @staticmethod
    def _normalize_prefix(prefix: str) -> str:
        """Absolute prefix with trailing separator so short roots do not false-match."""
        text = str(Path(prefix)).rstrip("\\/")
        if not text:
            return ""
        if len(text) >= 2 and text[1] == ":":  # Windows drive → backslash
            text = text.replace("/", "\\")
            return text + "\\"
        if "\\" in text:
            return text + "\\"
        return text + "/"

    @staticmethod
    def _apply_prefix(path: str, old_n: str, new_n: str) -> str | None:
        """Return path with old_n replaced by new_n, or None if no match."""
        root = old_n.rstrip("\\/")
        pl = path.lower()
        rl = root.lower()
        if pl == rl:
            return new_n.rstrip("\\/")
        if len(path) >= len(old_n) and path[: len(old_n)].lower() == old_n.lower():
            return new_n + path[len(old_n) :]
        for sep in ("\\", "/"):
            if pl.startswith(rl + sep):
                return new_n.rstrip("\\/") + path[len(root) :]
        return None

    def count_paths_with_prefix(self, prefix: str) -> int:
        norm = self._normalize_prefix(prefix)
        if not norm:
            return 0
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS n FROM media
            WHERE path LIKE ? ESCAPE '\\' COLLATE NOCASE
            """,
            (_like_prefix(norm),),
        ).fetchone()
        return int(row["n"]) if row else 0

    def find_remap_source_collisions(
        self, old_prefix: str, new_prefix: str
    ) -> list[str]:
        """Return human-readable collisions if remapping would violate unique source paths."""
        old_n = self._normalize_prefix(old_prefix)
        new_n = self._normalize_prefix(new_prefix)
        if not old_n or not new_n or old_n.lower() == new_n.lower():
            return []

        sources = self._conn.execute(
            """
            SELECT id, path FROM media
            WHERE parent_id IS NULL
            """
        ).fetchall()

        occupants: dict[str, list[tuple[int, str]]] = {}
        for row in sources:
            path = str(row["path"])
            remapped = self._apply_prefix(path, old_n, new_n)
            final = remapped if remapped is not None else path
            key = final.lower()
            occupants.setdefault(key, []).append((int(row["id"]), path))

        conflicts: list[str] = []
        for final_l, group in occupants.items():
            if len(group) < 2:
                continue
            sample_old = group[0][1]
            sample_new = self._apply_prefix(sample_old, old_n, new_n) or sample_old
            others = "; ".join(p for _, p in group[:5])
            more = f" (+{len(group) - 5} more)" if len(group) > 5 else ""
            conflicts.append(
                f"{sample_new}\n  would be shared by: {others}{more}"
            )
        return conflicts

    def remap_path_prefix(self, old_prefix: str, new_prefix: str) -> int:
        """Replace path prefix on media + peaks + project folder meta. Returns media rows updated."""
        old_n = self._normalize_prefix(old_prefix)
        new_n = self._normalize_prefix(new_prefix)
        if not old_n or not new_n:
            raise ValueError("Both old and new prefixes are required")
        if old_n.lower() == new_n.lower():
            return 0

        collisions = self.find_remap_source_collisions(old_n, new_n)
        if collisions:
            detail = "\n\n".join(collisions[:8])
            extra = (
                f"\n\n…and {len(collisions) - 8} more."
                if len(collisions) > 8
                else ""
            )
            raise ValueError(
                "Remap would create duplicate source paths "
                "(each source path must be unique):\n\n"
                f"{detail}{extra}"
            )

        updated = 0
        try:
            rows = self._conn.execute(
                """
                SELECT id, path FROM media
                WHERE path LIKE ? ESCAPE '\\' COLLATE NOCASE
                """,
                (_like_prefix(old_n),),
            ).fetchall()
            for row in rows:
                new_path = self._apply_prefix(str(row["path"]), old_n, new_n)
                if new_path is None:
                    continue
                self._conn.execute(
                    "UPDATE media SET path = ?, updated_at = ? WHERE id = ?",
                    (new_path, _utc_now(), row["id"]),
                )
                updated += 1

            peak_rows = self._conn.execute(
                """
                SELECT path FROM media_peaks
                WHERE path LIKE ? ESCAPE '\\' COLLATE NOCASE
                """,
                (_like_prefix(old_n),),
            ).fetchall()
            for row in peak_rows:
                path = str(row["path"])
                new_path = self._apply_prefix(path, old_n, new_n)
                if new_path is None:
                    continue
                existing = self._conn.execute(
                    "SELECT 1 FROM media_peaks WHERE path = ? COLLATE NOCASE",
                    (new_path,),
                ).fetchone()
                if existing:
                    self._conn.execute(
                        "DELETE FROM media_peaks WHERE path = ? COLLATE NOCASE",
                        (path,),
                    )
                else:
                    self._conn.execute(
                        "UPDATE media_peaks SET path = ? WHERE path = ? COLLATE NOCASE",
                        (new_path, path),
                    )

            for key in _PATH_META_KEYS:
                raw = self.get_meta(key)
                if raw is None or not str(raw).strip():
                    continue
                new_meta = self._apply_prefix(str(Path(raw)), old_n, new_n)
                if new_meta is None:
                    continue
                self._conn.execute(
                    """
                    INSERT INTO meta(key, value) VALUES(?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, new_meta),
                )

            self._conn.commit()
            return updated
        except sqlite3.IntegrityError as exc:
            self._conn.rollback()
            raise ValueError(
                "Remap failed: path collision with an existing catalog row.\n"
                "Choose a different new prefix, or remove the conflicting source first."
            ) from exc
        except Exception:
            self._conn.rollback()
            raise

    def counts_by_status(self) -> dict[str, dict[str, int]]:
        """Return status tallies split into sources vs crops, plus processed.

        ``processed`` is reported on its own because it is not a status: it
        counts sources with at least one materialized crop child.
        """
        sources = {s: 0 for s in STATUSES}
        crops = {s: 0 for s in STATUSES}
        rows = self._conn.execute(
            """
            SELECT
                CASE WHEN parent_id IS NULL THEN 'sources' ELSE 'crops' END AS kind,
                status,
                COUNT(*) AS n
            FROM media
            GROUP BY kind, status
            """
        ).fetchall()
        for r in rows:
            bucket = sources if r["kind"] == "sources" else crops
            status = str(r["status"])
            if status in bucket:
                bucket[status] = int(r["n"])
        return {
            "sources": sources,
            "crops": crops,
            "processed": {"sources": self.processed_source_count()},
            "crop_selections_total": self.crop_selections_total(),
            "crops_without_receipts": self.crops_without_receipts_count(),
        }

    def funnel_unreviewed_count(self) -> int:
        """Unreviewed sources still waiting in the default triage funnel."""
        row = self._conn.execute(
            f"""
            SELECT COUNT(*) AS n FROM media
            WHERE parent_id IS NULL
              AND role = 'source'
              AND status = 'unreviewed'
              AND NOT {_PROCESSED_SQL}
            """
        ).fetchone()
        return int(row["n"]) if row else 0

    def crop_selections_total(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM crop_selections"
        ).fetchone()
        return int(row["n"]) if row else 0

    def crops_without_receipts(self) -> list[MediaItem]:
        """Encodable hero/keep crops with no Resolve receipt — the re-run set."""
        return self.list_media(without_receipts=True)

    def crops_without_receipts_count(self) -> int:
        """How many encodable crops still owe a Resolve handoff."""
        row = self._conn.execute(
            f"SELECT COUNT(*) AS n FROM media WHERE {_UNSENT_CROP_SQL}"
        ).fetchone()
        return int(row["n"]) if row else 0

    def has_receipt(self, crop_id: int, dest: Path | str | None = None) -> bool:
        """True when the crop has a Resolve receipt (optionally at ``dest``)."""
        if dest is None:
            row = self._conn.execute(
                f"SELECT {_HAS_RECEIPT_SQL} AS ok FROM media WHERE id = ?",
                (crop_id,),
            ).fetchone()
            return bool(row["ok"]) if row else False
        raw = Path(dest)
        try:
            path_str = str(raw.resolve())
        except OSError:
            path_str = str(raw)
        row = self._conn.execute(
            """
            SELECT 1 AS ok FROM media
            WHERE parent_id = ?
              AND media_kind = 'attachment'
              AND role = 'proxy'
              AND path = ?
            """,
            (crop_id, path_str),
        ).fetchone()
        return row is not None

    def processed_source_count(self) -> int:
        """Sources with at least one materialized crop child."""
        row = self._conn.execute(
            f"SELECT COUNT(*) AS n FROM media WHERE {_PROCESSED_SQL}"
        ).fetchone()
        return int(row["n"]) if row else 0

    def all_for_export(self) -> list[MediaItem]:
        return self.list_media()

    def paths_for_statuses(self, statuses: Iterable[str]) -> list[str]:
        items = self.list_media(statuses=list(statuses))
        lines: list[str] = []
        for i in items:
            if i.is_segment and i.in_ms is not None and i.out_ms is not None:
                kind = f" {i.extract_kind}" if i.extract_kind else ""
                lines.append(f"{i.path}  # {i.in_ms}-{i.out_ms} {i.status}{kind}")
            else:
                lines.append(i.path)
        return lines

    def segments_for_encode(
        self,
        *,
        statuses: Sequence[str] = ("hero", "keep"),
        ids: Sequence[int] | None = None,
        include_audio: bool = False,
    ) -> list[MediaItem]:
        if ids is not None:
            items = []
            for mid in ids:
                item = self.get(mid)
                if item and item.is_segment and item.status in statuses:
                    items.append(item)
        else:
            items = self.list_media(statuses=list(statuses), segments_only=True)
        if include_audio:
            return items
        return [i for i in items if i.extract_kind == "av"]

    def get_peaks(
        self,
        path: str,
        file_size: int | None,
        date_modified: float | None,
    ) -> tuple[int, bytes] | None:
        row = self._conn.execute(
            """
            SELECT file_size, date_modified, bin_count, peaks
            FROM media_peaks WHERE path = ?
            """,
            (path,),
        ).fetchone()
        if row is None:
            return None
        if row["file_size"] != file_size or row["date_modified"] != date_modified:
            return None
        return int(row["bin_count"]), bytes(row["peaks"])

    def upsert_peaks(
        self,
        path: str,
        *,
        file_size: int | None,
        date_modified: float | None,
        bin_count: int,
        peaks: bytes,
    ) -> None:
        now = _utc_now()
        self._conn.execute(
            """
            INSERT INTO media_peaks(
                path, file_size, date_modified, bin_count, peaks, generated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                file_size = excluded.file_size,
                date_modified = excluded.date_modified,
                bin_count = excluded.bin_count,
                peaks = excluded.peaks,
                generated_at = excluded.generated_at
            """,
            (path, file_size, date_modified, bin_count, peaks, now),
        )
        self._conn.commit()

    def delete_peaks(self, path: str) -> None:
        self._conn.execute("DELETE FROM media_peaks WHERE path = ?", (path,))
        self._conn.commit()

    def get_crop_selections(self, parent_id: int) -> list[CropSelection]:
        rows = self._conn.execute(
            """
            SELECT in_ms, out_ms, status, extract_kind, sort_order
            FROM crop_selections
            WHERE parent_id = ?
            ORDER BY sort_order ASC, id ASC
            """,
            (parent_id,),
        ).fetchall()
        return [
            CropSelection(
                in_ms=int(r["in_ms"]),
                out_ms=int(r["out_ms"]),
                status=str(r["status"]),
                extract_kind=str(r["extract_kind"]),
                sort_order=int(r["sort_order"]),
            )
            for r in rows
        ]

    def list_all_crop_selections(self) -> dict[int, list[CropSelection]]:
        """Every draft in the project, grouped by source id.

        Ordered by the parent's shoot date so a materialize-all batch runs in
        the same order the stack shows. Sources with no drafts are absent.
        """
        rows = self._conn.execute(
            """
            SELECT d.parent_id, d.in_ms, d.out_ms, d.status,
                   d.extract_kind, d.sort_order
            FROM crop_selections d
            JOIN media m ON m.id = d.parent_id
            ORDER BY
                COALESCE(m.date_modified, m.date_created, 0) ASC,
                m.filename COLLATE NOCASE ASC,
                d.parent_id ASC,
                d.sort_order ASC,
                d.id ASC
            """
        ).fetchall()
        grouped: dict[int, list[CropSelection]] = {}
        for r in rows:
            grouped.setdefault(int(r["parent_id"]), []).append(
                CropSelection(
                    in_ms=int(r["in_ms"]),
                    out_ms=int(r["out_ms"]),
                    status=str(r["status"]),
                    extract_kind=str(r["extract_kind"]),
                    sort_order=int(r["sort_order"]),
                )
            )
        return grouped

    def set_crop_selections(self, parent_id: int, crops: Sequence[CropSelection]) -> None:
        parent = self.get(parent_id)
        if parent is None:
            raise ValueError(f"Parent {parent_id} not found")
        if parent.is_segment:
            raise ValueError("Draft crops belong on source clips only")
        try:
            self._conn.execute(
                "DELETE FROM crop_selections WHERE parent_id = ?", (parent_id,)
            )
            for i, crop in enumerate(crops):
                if crop.status not in SEGMENT_STATUSES:
                    raise ValueError(f"Invalid draft status: {crop.status}")
                if crop.extract_kind not in EXTRACT_KINDS:
                    raise ValueError(f"Invalid draft extract_kind: {crop.extract_kind}")
                a, b = int(crop.in_ms), int(crop.out_ms)
                if b < a:
                    a, b = b, a
                if b - a < 100:
                    continue
                self._conn.execute(
                    """
                    INSERT INTO crop_selections(
                        parent_id, in_ms, out_ms, status, extract_kind, sort_order
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (parent_id, a, b, crop.status, crop.extract_kind, i),
                )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def clear_crop_selections(self, parent_id: int) -> None:
        self._conn.execute(
            "DELETE FROM crop_selections WHERE parent_id = ?", (parent_id,)
        )
        self._conn.commit()

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> MediaItem:
        path = row["path"]
        available = True  # never Path.is_file() here — NAS probes freeze list/filter
        keys = row.keys()
        parent_id = row["parent_id"] if "parent_id" in keys else None
        in_ms = row["in_ms"] if "in_ms" in keys else None
        out_ms = row["out_ms"] if "out_ms" in keys else None
        extract_kind = row["extract_kind"] if "extract_kind" in keys else None
        media_kind = (
            str(row["media_kind"])
            if "media_kind" in keys and row["media_kind"]
            else "video"
        )
        role = str(row["role"]) if "role" in keys and row["role"] else (
            "cropped" if parent_id is not None else "source"
        )
        duration_sec = row["duration_sec"]
        if (
            parent_id is not None
            and in_ms is not None
            and out_ms is not None
            and not extract_kind
        ):
            duration_sec = (out_ms - in_ms) / 1000.0
        return MediaItem(
            id=row["id"],
            path=path,
            filename=row["filename"],
            file_size=row["file_size"],
            date_created=row["date_created"],
            date_modified=row["date_modified"],
            duration_sec=duration_sec,
            width=row["width"],
            height=row["height"],
            fps=row["fps"],
            video_codec=row["video_codec"] if "video_codec" in keys else None,
            audio_codec=row["audio_codec"] if "audio_codec" in keys else None,
            has_audio=row["has_audio"],
            status=row["status"],
            notes=row["notes"] or "",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            media_kind=media_kind,
            role=role,
            parent_id=parent_id,
            in_ms=in_ms,
            out_ms=out_ms,
            extract_kind=extract_kind,
            sample_rate=row["sample_rate"] if "sample_rate" in keys else None,
            audio_channels=(
                row["audio_channels"] if "audio_channels" in keys else None
            ),
            container=row["container"] if "container" in keys else None,
            linked_media_id=(
                row["linked_media_id"] if "linked_media_id" in keys else None
            ),
            original_id=row["original_id"] if "original_id" in keys else None,
            sync_offset_ms=(
                row["sync_offset_ms"] if "sync_offset_ms" in keys else None
            ),
            captured_at=row["captured_at"] if "captured_at" in keys else None,
            start_tc=row["start_tc"] if "start_tc" in keys else None,
            reel_name=row["reel_name"] if "reel_name" in keys else None,
            rotation=row["rotation"] if "rotation" in keys else None,
            available=available,
            crop_child_count=(
                int(row["crop_child_count"] or 0)
                if "crop_child_count" in keys
                else 0
            ),
            has_receipt=(
                bool(row["has_receipt"]) if "has_receipt" in keys else False
            ),
            draft_hero=(
                bool(row["draft_hero"]) if "draft_hero" in keys else False
            ),
            draft_keep=(
                bool(row["draft_keep"]) if "draft_keep" in keys else False
            ),
        )
