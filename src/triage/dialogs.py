"""Modal dialogs for catalog setup, Export selects, and tool installs."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QSettings, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from triage.collapsible import CollapsiblePanel, HintChevron
from triage.cropping import path_is_under
from triage.db import (
    AUDIO_CROP_FORMATS,
    ENCODE_PROFILE_KEYS,
    Catalog,
    CropSelection,
    MediaItem,
    ProjectPaths,
    default_project_paths,
    ensure_project_layout,
)
from triage.encoding import (
    disk_free_bytes,
    estimate_encode_bytes,
)
from triage.exporting import estimate_selects_bytes
from triage.formatters import _fmt_size
from triage.fsutil import (
    invalidate_availability,
    path_is_file_quick,
    path_volume_reachable_quick,
)
from triage.resources import icon_path
from triage.tools import (
    ffmpeg_available,
    install_ffmpeg_via_winget,
    install_vlc_via_winget,
    refresh_ffmpeg_cache,
    refresh_vlc_cache,
    resolve_ffmpeg,
    vlc_available,
    winget_available,
)
from triage.workers import _WingetInstallWorker

_SETTINGS_ORG = "triage"
_SETTINGS_APP = "Triage"
_SETTINGS_LAST_CATALOG = "last_catalog_path"
_SETTINGS_RECENT_CATALOGS = "recent_catalog_paths"
_SETTINGS_OPEN_EXPORT_FOLDER = "export/open_folder_when_done"
_SETTINGS_WRITE_RESOLVE_CSV = "export/write_resolve_csv"
_RECENT_MAX = 8


def _confirm_export_dirs_outside_project(
    parent: QWidget,
    project_root: Path,
    labeled_dirs: list[tuple[str, Path]],
) -> bool:
    """Warn when write destinations leave the project folder. False = cancel."""
    outside = [
        f"{label}: {path}"
        for label, path in labeled_dirs
        if str(path).strip() and not path_is_under(path, [project_root])
    ]
    if not outside:
        return True
    answer = QMessageBox.question(
        parent,
        "Outside catalog folder",
        "These export folders are outside the catalog folder:\n\n"
        + "\n".join(outside[:8])
        + (f"\n… and {len(outside) - 8} more" if len(outside) > 8 else "")
        + f"\n\nCatalog folder:\n{project_root}\n\n"
        "Outputs may overwrite files there. Continue anyway?",
        QMessageBox.Yes | QMessageBox.No,
        QMessageBox.No,
    )
    return answer == QMessageBox.Yes


def _settings() -> QSettings:
    return QSettings(_SETTINGS_ORG, _SETTINGS_APP)


def _coerce_settings_bool(raw: object, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return default


def load_open_export_folder_when_done() -> bool:
    """User habit: open the export folder in File Explorer after a batch."""
    raw = _settings().value(_SETTINGS_OPEN_EXPORT_FOLDER, True)
    return _coerce_settings_bool(raw, True)


def save_open_export_folder_when_done(enabled: bool) -> None:
    _settings().setValue(_SETTINGS_OPEN_EXPORT_FOLDER, bool(enabled))


def load_write_resolve_csv() -> bool:
    """User habit: write triage_resolve.csv next to a selects/encode bag."""
    raw = _settings().value(_SETTINGS_WRITE_RESOLVE_CSV, True)
    return _coerce_settings_bool(raw, True)


def save_write_resolve_csv(enabled: bool) -> None:
    _settings().setValue(_SETTINGS_WRITE_RESOLVE_CSV, bool(enabled))


def export_folder_to_open(
    mode: str,
    selects_dir: Path | None,
    encode_dir: Path | None,
) -> Path | None:
    """Folder to reveal after a batch. Selects wins when both were written."""
    if mode in ("selects", "selects_encode"):
        return selects_dir
    if mode == "encode":
        return encode_dir
    return selects_dir or encode_dir


def open_local_folder(path: Path) -> bool:
    """Open a directory in File Explorer. False if missing or the OS refuses."""
    folder = Path(path)
    try:
        if not folder.is_dir():
            return False
        target = folder.resolve()
    except OSError:
        return False
    return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))))


def get_last_catalog_path_raw() -> Path | None:
    """Last catalog path from settings, even when offline."""
    raw = _settings().value(_SETTINGS_LAST_CATALOG, "") or ""
    text = str(raw).strip()
    return Path(text) if text else None


def get_last_catalog_path() -> Path | None:
    raw = _settings().value(_SETTINGS_LAST_CATALOG, "") or ""
    text = str(raw).strip()
    if not text:
        return None
    path = Path(text)
    return path if path_is_file_quick(path) else None  # is_file() freezes on unplugged SSDs


def set_last_catalog_path(path: Path) -> None:
    resolved = Path(path)
    _settings().setValue(_SETTINGS_LAST_CATALOG, str(resolved))
    add_recent_catalog_path(resolved)


def _recent_catalog_path_strings() -> list[str]:
    raw = _settings().value(_SETTINGS_RECENT_CATALOGS, [])
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [raw] if raw.strip() else []
    else:
        try:
            items = list(raw)
        except TypeError:
            items = []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= _RECENT_MAX:
            break
    return out


def get_recent_catalog_paths_raw() -> list[Path]:
    """Recents from settings, including catalogs that are offline or deleted."""
    return [Path(text) for text in _recent_catalog_path_strings()]


def get_recent_catalog_paths() -> list[Path]:
    """Recents whose catalog file is reachable right now."""
    return [path for path in get_recent_catalog_paths_raw() if path_is_file_quick(path)]


def add_recent_catalog_path(path: Path) -> None:
    """Remember a catalog. Offline recents stay in the list until forgotten."""
    path = Path(path)
    key = str(path)
    existing = [
        str(p) for p in get_recent_catalog_paths_raw() if str(p).lower() != key.lower()
    ]
    merged = [key] + existing
    _settings().setValue(_SETTINGS_RECENT_CATALOGS, merged[:_RECENT_MAX])


def remove_recent_catalog_path(path: Path) -> None:
    """Forget a catalog from recents (and last-opened if it matches)."""
    key = str(Path(path)).lower()
    remaining = [
        str(p) for p in get_recent_catalog_paths_raw() if str(p).lower() != key
    ]
    _settings().setValue(_SETTINGS_RECENT_CATALOGS, remaining[:_RECENT_MAX])
    last = get_last_catalog_path_raw()
    if last is not None and str(last).lower() == key:
        _settings().remove(_SETTINGS_LAST_CATALOG)


def _catalog_session_group(catalog_path: Path) -> str:
    key = str(Path(catalog_path).resolve()).lower()
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    return f"session/{digest}"


def load_catalog_session(catalog_path: Path) -> dict[str, object]:
    """Return persisted stack filters and last clip id for a catalog."""
    settings = _settings()
    group = _catalog_session_group(catalog_path)
    settings.beginGroup(group)

    session = {
        "filter": str(settings.value("filter", "all") or "all"),
        "kind": str(settings.value("kind", "all") or "all"),
        "hide_skip": _coerce_settings_bool(settings.value("hide_skip", True), True),
        "hide_processed": _coerce_settings_bool(
            settings.value("hide_processed", False), False
        ),
        "search": str(settings.value("search", "") or ""),
        "clip_id": int(settings.value("clip_id", 0) or 0),
        "order": str(settings.value("order", "date_asc") or "date_asc"),
    }
    settings.endGroup()
    return session


def save_catalog_session(
    catalog_path: Path,
    *,
    filter_mode: str,
    kind_mode: str,
    hide_skip: bool,
    hide_processed: bool,
    search: str,
    clip_id: int | None,
    order: str = "date_asc",
) -> None:
    """Persist stack filters and current clip for the next launch."""
    settings = _settings()
    group = _catalog_session_group(catalog_path)
    settings.beginGroup(group)
    settings.setValue("filter", filter_mode)
    settings.setValue("kind", kind_mode)
    settings.setValue("hide_skip", hide_skip)
    settings.setValue("hide_processed", hide_processed)
    settings.setValue("search", search)
    settings.setValue("clip_id", int(clip_id or 0))
    settings.setValue("order", order)
    settings.endGroup()


def _dir_browse_row(parent: QWidget, edit: QLineEdit, title: str) -> QWidget:
    row = QWidget()
    h = QHBoxLayout(row)
    h.setContentsMargins(0, 0, 0, 0)
    btn = QPushButton("Browse…")

    def browse() -> None:
        start = edit.text().strip() or str(documents_dir())
        folder = QFileDialog.getExistingDirectory(parent, title, start)
        if folder:
            edit.setText(folder)

    btn.clicked.connect(browse)
    h.addWidget(edit)
    h.addWidget(btn)
    return row


def _labeled_row(label: str, field: QWidget) -> QWidget:
    """Label + control in one widget so a whole row hides together."""
    row = QWidget()
    h = QHBoxLayout(row)
    h.setContentsMargins(0, 0, 0, 0)
    caption = QLabel(label)
    caption.setMinimumWidth(120)
    h.addWidget(caption)
    h.addWidget(field, stretch=1)
    return row


def _indented_row(field: QWidget) -> QWidget:
    """Sub-option of the radio button above it."""
    row = QWidget()
    h = QHBoxLayout(row)
    h.setContentsMargins(24, 0, 0, 0)
    h.addWidget(field, stretch=1)
    return row


@dataclass
class ExportFilesContext:
    """Precomputed catalog facts the Export selects sheet describes.

    Built once by the caller so switching radio buttons re-reads nothing from
    SQLite; ``projected`` are the unsaved crops the selections would become.
    """

    selection_jobs: list[tuple[MediaItem, list[CropSelection]]]
    projected: list[MediaItem]
    encode_new: list[MediaItem]
    encode_all: list[MediaItem]
    parents: dict[int, MediaItem]
    stills: list[MediaItem] = field(default_factory=list)
    wholes: list[MediaItem] = field(default_factory=list)

    @property
    def selection_total(self) -> int:
        return sum(len(drafts) for _, drafts in self.selection_jobs)

    @property
    def selection_sources(self) -> int:
        return len(self.selection_jobs)

    @property
    def audio_selection_total(self) -> int:
        return sum(
            1
            for _, drafts in self.selection_jobs
            for d in drafts
            if d.extract_kind == "audio"
        )

    @property
    def can_write_selects(self) -> bool:
        return (
            self.selection_total > 0
            or bool(self.stills)
            or bool(self.wholes)
        )

    @property
    def can_encode(self) -> bool:
        return bool(self.encode_all)


class ExportFilesDialog(QDialog):
    """One sheet for an Export selects batch: what, where, policy, this run."""

    def __init__(
        self,
        mode: str,
        catalog: Catalog,
        context: ExportFilesContext,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._catalog = catalog
        self.ctx = context
        self.setWindowTitle("Export selects")
        self.setMinimumWidth(560)

        self.mode = mode
        self.selects_dir: Path | None = None
        self.encode_dir: Path | None = None
        self.encode_scope = "new"
        self.overwrite = False
        self.timeout_sec: float = 0.0
        self.open_folder_when_done = True
        self.write_resolve_csv = True
        self._ui_ready = False  # radio/combo signals fire during construction

        paths = catalog.get_paths()
        layout = QVBoxLayout(self)
        layout.addWidget(self._build_what(mode))
        layout.addWidget(self._build_where(paths))
        layout.addWidget(self._build_policy())
        layout.addWidget(self._build_facts())

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel
        )
        self.buttons.button(QDialogButtonBox.Ok).setText("Run")
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self._ui_ready = True
        self._refresh()

    def _build_what(self, mode: str) -> QWidget:
        box = QGroupBox("What")
        col = QVBoxLayout(box)
        bag = (
            f"{self.ctx.selection_total} crops · "
            f"{len(self.ctx.stills)} stills · "
            f"{len(self.ctx.wholes)} wholes"
        )

        self.radio_selects = QRadioButton(f"Write selects ({bag})")
        self.radio_encode = QRadioButton("Encode (DNxHR)")
        self.radio_both = QRadioButton(f"Write selects ({bag}), then encode")
        self.radio_selects.setEnabled(self.ctx.can_write_selects)
        self.radio_both.setEnabled(self.ctx.can_write_selects)
        self.radio_encode.setEnabled(self.ctx.can_encode)

        self._modes = QButtonGroup(self)
        for btn, key in (
            (self.radio_selects, "selects"),
            (self.radio_encode, "encode"),
            (self.radio_both, "selects_encode"),
        ):
            self._modes.addButton(btn)
            btn.setProperty("mode", key)
            btn.toggled.connect(self._refresh)

        self.scope_combo = QComboBox()
        self.scope_combo.addItem(
            f"Not encoded yet ({len(self.ctx.encode_new)})", "new"
        )
        self.scope_combo.addItem(
            f"All hero + keep ({len(self.ctx.encode_all)})", "all"
        )
        self.scope_combo.currentIndexChanged.connect(self._refresh)
        scope_wrap = QWidget()
        scope_col = QVBoxLayout(scope_wrap)
        scope_col.setContentsMargins(24, 0, 0, 0)
        scope_col.setSpacing(2)
        scope_col.addWidget(self.scope_combo)
        self.scope_row = scope_wrap
        col.addWidget(self.radio_selects)
        col.addWidget(
            _indented_row(
                HintChevron(
                    "About selects",
                    "Crops start at the previous keyframe. "
                    "Wholes and stills are copies.",
                )
            )
        )
        col.addWidget(self.radio_encode)
        col.addWidget(self.scope_row)
        col.addWidget(self.radio_both)

        chosen = mode if mode in ("selects", "encode", "selects_encode") else "selects"
        wanted = {
            "selects": self.radio_selects,
            "encode": self.radio_encode,
            "selects_encode": self.radio_both,
        }[chosen]
        if not wanted.isEnabled():
            wanted = next(
                (
                    b
                    for b in (self.radio_selects, self.radio_encode, self.radio_both)
                    if b.isEnabled()
                ),
                wanted,
            )
        wanted.setChecked(True)
        return box

    def _build_where(self, paths: ProjectPaths | None) -> QWidget:
        box = QGroupBox("Where")
        col = QVBoxLayout(box)

        self.selects_edit = QLineEdit(str(paths.selects) if paths else "")
        self.selects_edit.setPlaceholderText("Selects folder…")
        self.selects_edit.textChanged.connect(self._refresh)
        self.selects_row = _labeled_row(
            "Selects folder:",
            _dir_browse_row(self, self.selects_edit, "Selects folder"),
        )
        col.addWidget(self.selects_row)

        self.audio_format_combo = QComboBox()
        for fmt in AUDIO_CROP_FORMATS:
            label = "WAV (PCM)" if fmt == "wav" else "M4A (AAC/copy)"
            self.audio_format_combo.addItem(label, fmt)
        idx = self.audio_format_combo.findData(
            self._catalog.get_audio_crop_format()
        )
        if idx >= 0:
            self.audio_format_combo.setCurrentIndex(idx)
        audio_fmt_wrap = QWidget()
        audio_fmt_col = QVBoxLayout(audio_fmt_wrap)
        audio_fmt_col.setContentsMargins(0, 0, 0, 0)
        audio_fmt_col.setSpacing(2)
        audio_fmt_col.addWidget(
            _labeled_row("Audio crop format:", self.audio_format_combo)
        )
        audio_fmt_col.addWidget(
            HintChevron(
                "About audio format",
                "Does not rewrite files already written.",
            )
        )
        self.audio_format_row = audio_fmt_wrap
        col.addWidget(self.audio_format_row)

        self.encode_edit = QLineEdit(str(paths.encode) if paths else "")
        self.encode_edit.setPlaceholderText("Encode root folder…")
        self.encode_edit.textChanged.connect(self._refresh)
        self.encode_row = _labeled_row(
            "Encode folder:",
            _dir_browse_row(self, self.encode_edit, "Encode folder"),
        )
        col.addWidget(self.encode_row)

        self.save_defaults_check = QCheckBox("Remember folders")
        col.addWidget(self.save_defaults_check)
        self.open_folder_check = QCheckBox("Open in File Explorer when done")
        self.open_folder_check.setChecked(load_open_export_folder_when_done())
        col.addWidget(self.open_folder_check)
        self.write_csv_check = QCheckBox("Write Resolve metadata CSV")
        self.write_csv_check.setChecked(load_write_resolve_csv())
        col.addWidget(self.write_csv_check)
        col.addWidget(
            HintChevron(
                "About the CSV",
                "triage_resolve.csv next to the bag. "
                "File Name matches the encoded .mov (or select). "
                "Start/End TC are in/out marks (non-drop), not camera TC. "
                "Import in Resolve by filename.",
            )
        )
        return box

    def _build_policy(self) -> QWidget:
        box = QGroupBox("Policy")
        col = QVBoxLayout(box)

        self.collision_combo = QComboBox()
        self.collision_combo.addItem("Skip existing files", False)
        self.collision_combo.addItem("Overwrite existing files", True)
        self.collision_combo.currentIndexChanged.connect(self._refresh)
        col.addWidget(_labeled_row("If a file exists:", self.collision_combo))

        self.timeout_combo = QComboBox()
        for label, sec in (
            ("No timeout", 0.0),
            ("1 hour", 3600.0),
            ("4 hours", 14400.0),
            ("24 hours", 86400.0),
        ):
            self.timeout_combo.addItem(label, sec)
        advanced_body = QWidget()
        advanced_col = QVBoxLayout(advanced_body)
        advanced_col.setContentsMargins(0, 0, 0, 0)
        advanced_col.addWidget(_labeled_row("Per-file timeout:", self.timeout_combo))
        advanced_col.addWidget(
            HintChevron(
                "What timeout means",
                "Limit per file, not the whole batch. Cancel always works.",
            )
        )
        col.addWidget(
            CollapsiblePanel(
                "Advanced",
                advanced_body,
                settings_key="export_files_advanced",
                expanded=False,
            )
        )
        return box

    def _build_facts(self) -> QWidget:
        self.facts_box = QWidget()
        col = QVBoxLayout(self.facts_box)
        col.setContentsMargins(0, 8, 0, 0)
        self.facts_label = QLabel("")
        self.facts_label.setWordWrap(True)
        self.facts_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        col.addWidget(self.facts_label)

        self.warn_label = QLabel("")
        self.warn_label.setWordWrap(True)
        self.warn_label.setStyleSheet("color: #b34; font-weight: bold;")
        col.addWidget(self.warn_label)

        self.continue_check = QCheckBox("Run anyway")
        self.continue_check.toggled.connect(self._refresh)
        col.addWidget(self.continue_check)
        return self.facts_box

    def selected_mode(self) -> str:
        for btn in (self.radio_selects, self.radio_encode, self.radio_both):
            if btn.isChecked():
                return str(btn.property("mode"))
        return "selects"

    def _resolve_items(self, mode: str) -> list[MediaItem]:
        if mode == "selects_encode":
            return self.ctx.projected
        if self.scope_combo.currentData() == "all":
            return self.ctx.encode_all
        return self.ctx.encode_new

    def _refresh(self) -> None:
        if not getattr(self, "_ui_ready", False):
            return
        mode = self.selected_mode()
        writing = mode in ("selects", "selects_encode")
        resolving = mode in ("encode", "selects_encode")
        needs_audio = writing and self.ctx.audio_selection_total > 0
        skip_existing = not bool(self.collision_combo.currentData())

        self.scope_row.setVisible(mode == "encode")
        self.selects_row.setVisible(writing)
        self.audio_format_row.setVisible(needs_audio)
        self.encode_row.setVisible(resolving)

        facts: list[str] = []
        shortfalls: list[str] = []
        if writing:
            selects_root = Path(self.selects_edit.text().strip() or ".")
            bag = estimate_selects_bytes(
                stills=self.ctx.stills,
                wholes=self.ctx.wholes,
                crop_jobs=self.ctx.selection_jobs,
                dest_dir=selects_root,
                audio_format=str(
                    self.audio_format_combo.currentData()
                    or self._catalog.get_audio_crop_format()
                ),
                skip_existing=skip_existing,
            )
            free_sel = disk_free_bytes(selects_root)
            est_s = _fmt_size(bag) if bag > 0 else "0 B"
            free_s = _fmt_size(free_sel) if free_sel is not None else "unknown"
            facts.append(
                f"{self.ctx.selection_total} crops · "
                f"{len(self.ctx.stills)} stills · "
                f"{len(self.ctx.wholes)} wholes · "
                f"~{est_s} · {free_s} free"
            )
            if bag > 0 and free_sel is not None and bag > free_sel:
                shortfalls.append(f"Selects: ~{_fmt_size(bag)}, {_fmt_size(free_sel)} free.")
        if resolving:
            items = self._resolve_items(mode)
            encode_root = Path(self.encode_edit.text().strip() or ".")
            profiles = self._catalog.get_encode_profiles()
            estimate = estimate_encode_bytes(
                items, parents=self.ctx.parents, profiles=profiles
            )
            free_enc = disk_free_bytes(encode_root)
            est_e = _fmt_size(estimate) if estimate > 0 else "unknown"
            free_e = _fmt_size(free_enc) if free_enc is not None else "unknown"
            facts.append(f"Encode ~{est_e} · {free_e} free")
            if estimate > 0 and free_enc is not None and estimate > free_enc:
                shortfalls.append(
                    f"Encode: ~{_fmt_size(estimate)}, {_fmt_size(free_enc)} free."
                )

        shortfall = bool(shortfalls)
        self.facts_label.setText("\n".join(facts))
        self.facts_box.setVisible(bool(facts))
        self.warn_label.setText("\n".join(shortfalls))
        self.warn_label.setVisible(shortfall)
        self.continue_check.setVisible(shortfall)
        if not shortfall:
            self.continue_check.setChecked(False)

        ok = self.buttons.button(QDialogButtonBox.Ok)
        blocked = shortfall and not self.continue_check.isChecked()
        ok.setEnabled(
            not blocked
            and (self.ctx.can_write_selects if writing else True)
            and (self.ctx.can_encode if mode == "encode" else True)
        )

    def _accept(self) -> None:
        mode = self.selected_mode()
        writing = mode in ("selects", "selects_encode")
        resolving = mode in ("encode", "selects_encode")
        needs_audio = writing and self.ctx.audio_selection_total > 0

        existing = self._catalog.get_paths()
        media = existing.media if existing else Path()
        selects = existing.selects if existing else Path()
        resolve = existing.encode if existing else Path()

        if writing:
            text = self.selects_edit.text().strip()
            if not text:
                QMessageBox.warning(self, "Selects folder", "Choose a selects folder.")
                return
            self.selects_dir = Path(text)
            selects = self.selects_dir
        if resolving:
            text = self.encode_edit.text().strip()
            if not text:
                QMessageBox.warning(
                    self, "Encode folder", "Choose an encode folder."
                )
                return
            self.encode_dir = Path(text)
            resolve = self.encode_dir

        labeled: list[tuple[str, Path]] = []
        if self.selects_dir is not None:
            labeled.append(("Selects", self.selects_dir))
        if self.encode_dir is not None:
            labeled.append(("Encode", self.encode_dir))
        if labeled and not _confirm_export_dirs_outside_project(
            self, self._catalog.db_path.parent, labeled
        ):
            return

        if media and selects and resolve and self.save_defaults_check.isChecked():
            self._catalog.set_paths(
                ProjectPaths(
                    media=media,
                    selects=selects,
                    encode=resolve,
                )
            )
        if needs_audio and self.save_defaults_check.isChecked():
            fmt = self.audio_format_combo.currentData()
            if fmt:
                self._catalog.set_audio_crop_format(str(fmt))

        self.mode = mode
        self.encode_scope = str(self.scope_combo.currentData() or "new")
        self.overwrite = bool(self.collision_combo.currentData())
        data = self.timeout_combo.currentData()
        self.timeout_sec = float(data) if data is not None else 0.0
        self.open_folder_when_done = self.open_folder_check.isChecked()
        save_open_export_folder_when_done(self.open_folder_when_done)
        self.write_resolve_csv = self.write_csv_check.isChecked()
        save_write_resolve_csv(self.write_resolve_csv)
        self.accept()

    def encode_items(self) -> list[MediaItem]:
        """Crops the accepted encode phase will process."""
        return self._resolve_items(self.mode)


_HOME_ROLE_MISSING = int(Qt.UserRole) + 1
_HOME_ROLE_DRIVE_OFFLINE = int(Qt.UserRole) + 2

_HOME_STYLE = """
QDialog#homeScreen {
    background-color: #242424;
}
QLabel#homeTitle {
    color: #f2f2f2;
    font-size: 28px;
    font-weight: 600;
}
QPushButton#homeNew {
    background-color: #2d6a4f;
    color: white;
    font-size: 15px;
    font-weight: 600;
    padding: 12px 22px;
    border: none;
    border-radius: 4px;
    min-width: 200px;
    min-height: 44px;
}
QPushButton#homeNew:hover {
    background-color: #35805e;
}
QPushButton#homeNew:pressed {
    background-color: #245a43;
}
QPushButton#homeOpen {
    background: transparent;
    color: #b0b0b0;
    border: none;
    text-align: left;
    padding: 8px 4px;
    font-size: 13px;
}
QPushButton#homeOpen:hover {
    color: #ffffff;
}
QLabel#homeRecentsHeading {
    color: #8a8a8a;
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.6px;
}
QListWidget#homeRecents {
    background: #1c1c1c;
    color: #ececec;
    border: 1px solid #333;
    border-radius: 4px;
    font-size: 15px;
    padding: 4px;
    outline: none;
}
QListWidget#homeRecents::item {
    padding: 0;
    border-radius: 3px;
}
QListWidget#homeRecents::item:selected {
    background: #2d6a4f;
    color: white;
}
QListWidget#homeRecents[missingSelected="true"]::item:selected {
    background: #3a3a3a;
    color: #c4a35a;
}
QListWidget#homeRecents::item:hover:!selected {
    background: #2a2a2a;
}
QListWidget#homeRecents::item:!enabled {
    color: #666;
}
QWidget#homeRecentRow {
    background: transparent;
}
QLabel#homeRecentLabel {
    background: transparent;
    color: #ececec;
    font-size: 15px;
}
QToolButton#homeForget {
    background: transparent;
    color: #9a9a9a;
    border: none;
    font-size: 16px;
    font-weight: 600;
    padding: 0 4px;
    min-width: 22px;
    min-height: 22px;
}
QToolButton#homeForget:hover {
    color: #ffffff;
}
QLabel#homeBlurb {
    color: #8a8a8a;
    font-size: 12px;
    max-width: 220px;
}
QLabel#homeLoc {
    color: #7a7a7a;
    font-size: 11px;
}
QFrame#homeRule {
    color: #333;
}
"""


def project_folder_path(catalog_path: Path) -> Path:
    """Project folder for a catalog (`MyDoc` from `MyDoc/triage.db`)."""
    path = Path(catalog_path)
    if path.name.lower() == "triage.db":
        return path.parent
    return path


def project_display_name(catalog_path: Path) -> str:
    """Folder name for a catalog path (`MyDoc` from `MyDoc/triage.db`)."""
    path = Path(catalog_path)
    if path.name.lower() == "triage.db":
        return path.parent.name or path.name
    if path.suffix.lower() == ".db":
        return path.stem or path.name
    return path.name


def project_location_label(catalog_path: Path) -> str:
    """Short parent/project label for recents (`Documents/MyDoc`)."""
    root = project_folder_path(catalog_path)
    parent = root.parent
    if parent.name and parent != root:
        return f"{parent.name}/{root.name}"
    return str(root)


def catalog_path_from_user_choice(
    path: Path, *, walk_up: bool = True
) -> Path | None:
    """Resolve a folder or .db path to triage.db. Optionally checks one directory up."""
    chosen = Path(path)
    if path_is_file_quick(chosen):
        return chosen if chosen.suffix.lower() == ".db" else None
    direct = chosen / "triage.db"
    if path_is_file_quick(direct):
        return direct
    if walk_up:
        parent_db = chosen.parent / "triage.db"
        if path_is_file_quick(parent_db):
            return parent_db
    return None


@dataclass(frozen=True)
class HomeRecentEntry:
    path: Path
    missing: bool
    drive_offline: bool = False


def catalog_missing_kind(path: Path, *, use_cache: bool = True) -> str | None:
    """None if the catalog file is present; else 'drive_offline' or 'not_on_disk'."""
    if path_is_file_quick(path, use_cache=use_cache):
        return None
    if path_volume_reachable_quick(path, use_cache=use_cache):
        return "not_on_disk"
    return "drive_offline"


def recent_catalog_label(
    path: Path, *, missing: bool, drive_offline: bool = False
) -> str:
    """Home / Open Recent label, with a tag when the catalog is unreachable."""
    name = project_display_name(path)
    if not missing:
        return name
    tag = "drive offline" if drive_offline else "not on disk"
    return f"{name}  ·  {tag}"


def recent_catalog_missing_hint(*, drive_offline: bool) -> str:
    if drive_offline:
        return "Drive offline — reconnect, then retry"
    return "Not on disk — deleted or moved"


def prompt_missing_catalog(
    parent: QWidget | None, path: Path, *, drive_offline: bool
) -> str:
    """Ask what to do with an unreachable recent. retry / browse / remove / cancel."""
    name = project_display_name(path)
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle("Catalog missing")
    box.setText(f"Can't reach {name}")
    if drive_offline:
        box.setInformativeText("Reconnect the drive, then retry.")
    else:
        box.setInformativeText(
            "This catalog isn't on disk. It may have been deleted or moved."
        )
    retry_btn = box.addButton("Retry", QMessageBox.AcceptRole)
    open_btn = box.addButton("Open catalog…", QMessageBox.ActionRole)
    remove_btn = box.addButton("Remove from recents", QMessageBox.ActionRole)
    box.addButton(QMessageBox.Cancel)
    box.exec()
    clicked = box.clickedButton()
    if clicked == retry_btn:
        return "retry"
    if clicked == open_btn:
        return "browse"
    if clicked == remove_btn:
        return "remove"
    return "cancel"


def home_recent_entries() -> list[HomeRecentEntry]:
    """Catalogs for the home list: last first, then recents. Missing stay listed."""
    last_raw = get_last_catalog_path_raw()
    out: list[HomeRecentEntry] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        key = str(path).lower()
        if key in seen:
            return
        seen.add(key)
        kind = catalog_missing_kind(path)
        out.append(
            HomeRecentEntry(
                path=path,
                missing=kind is not None,
                drive_offline=kind == "drive_offline",
            )
        )

    if last_raw is not None:
        _add(last_raw)
    for path in get_recent_catalog_paths_raw():
        _add(path)
    return out


def _catalog_paths_equal(a: Path, b: Path) -> bool:
    return str(Path(a)).lower() == str(Path(b)).lower()


def known_catalog_paths() -> list[Path]:
    """Last-opened plus recents, de-duplicated, including missing catalogs."""
    out: list[Path] = []
    seen: set[str] = set()
    last = get_last_catalog_path_raw()
    paths = ([last] if last is not None else []) + get_recent_catalog_paths_raw()
    for path in paths:
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def folder_entry_names(root: Path, *, limit: int = 8) -> tuple[str, ...]:
    """Sorted names in a folder, capped for dialog copy."""
    if not root.is_dir():
        return ()
    try:
        names = sorted(p.name for p in root.iterdir())
    except OSError:
        return ()
    return tuple(names[:limit])


@dataclass(frozen=True)
class CreateCatalogPlan:
    """How New catalog should treat a chosen folder."""

    kind: str
    root: Path
    db_path: Path
    leftovers: tuple[str, ...] = ()


def plan_create_catalog(
    parent: Path,
    name: str,
    *,
    known: list[Path] | None = None,
) -> CreateCatalogPlan:
    """Classify a New catalog target before creating folders or a db.

    kind is one of: new, open_existing, recreate_missing_recent,
    folder_exists, not_a_folder.
    """
    root = Path(parent) / name
    db_path = root / "triage.db"
    if known is None:
        known = known_catalog_paths()
    if db_path.exists():
        return CreateCatalogPlan("open_existing", root, db_path)
    if root.exists() and not root.is_dir():
        return CreateCatalogPlan("not_a_folder", root, db_path)
    leftovers = folder_entry_names(root)
    remembered = any(_catalog_paths_equal(db_path, path) for path in known)
    if remembered:
        return CreateCatalogPlan(
            "recreate_missing_recent", root, db_path, leftovers
        )
    if root.is_dir():
        return CreateCatalogPlan("folder_exists", root, db_path, leftovers)
    return CreateCatalogPlan("new", root, db_path)


def _format_leftover_names(names: tuple[str, ...]) -> str:
    if not names:
        return ""
    shown = "\n".join(f"  {name}" for name in names[:8])
    return f"\n\nThe folder still has:\n{shown}\nThose files stay."


def _open_catalog_start_dir() -> str:
    start = get_last_catalog_path() or get_last_catalog_path_raw()
    if start is not None:
        project_root = start.parent
        parent = project_root.parent
        if parent.name and parent != project_root:
            return str(parent)
        return str(project_root)
    return str(documents_dir())


def prompt_open_catalog(parent: QWidget | None = None) -> Path | None:
    """Ask the user to pick a catalog folder; return triage.db or None."""
    folder = QFileDialog.getExistingDirectory(
        parent,
        "Open catalog",
        _open_catalog_start_dir(),
    )
    if not folder:
        return None
    catalog = catalog_path_from_user_choice(Path(folder))
    if catalog is None:
        QMessageBox.information(
            parent,
            "Open catalog",
            "No Triage catalog in this folder.",
        )
        return None
    return catalog


def pick_catalog_path() -> Path | None:
    """Launch the home screen: new catalog, recents, or open a folder."""
    dlg = StartupDialog()
    if dlg.exec() != QDialog.Accepted or dlg.path is None:
        return None
    return dlg.path


class HomeRecentRow(QWidget):
    """Recent row with a forget × that never deletes catalog files."""

    def __init__(
        self,
        label: str,
        *,
        missing: bool,
        on_select,
        on_open,
        on_forget,
        on_menu,
    ) -> None:
        super().__init__()
        self.setObjectName("homeRecentRow")
        self._missing = missing
        self._selected = False
        self._hovered = False
        self._on_select = on_select
        self._on_open = on_open
        self._on_forget = on_forget

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 6, 8)
        layout.setSpacing(4)

        self._label = QLabel(label)
        self._label.setObjectName("homeRecentLabel")
        self._label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        layout.addWidget(self._label, stretch=1)

        self._forget = QToolButton()
        self._forget.setObjectName("homeForget")
        self._forget.setText("×")
        self._forget.setCursor(Qt.PointingHandCursor)
        self._forget.setFocusPolicy(Qt.NoFocus)
        self._forget.setFixedWidth(22)
        self._forget.setToolTip("Remove from recents — files stay on disk.")
        self._forget.clicked.connect(lambda _checked=False: self._on_forget())
        layout.addWidget(self._forget, alignment=Qt.AlignVCenter)

        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(on_menu)
        self.set_selected(False)

    def set_selected(self, selected: bool) -> None:
        self._selected = selected
        if selected and self._missing:
            color = "#c4a35a"
        elif selected:
            color = "#ffffff"
        elif self._missing:
            color = "#9a9a9a"
        else:
            color = "#ececec"
        self._label.setStyleSheet(f"color: {color}; background: transparent;")
        self._sync_forget()

    def _sync_forget(self) -> None:
        show = self._selected or self._hovered
        self._forget.setEnabled(show)
        self._forget.setAttribute(Qt.WA_TransparentForMouseEvents, not show)
        color = "#d0d0d0" if show else "transparent"
        self._forget.setStyleSheet(
            "background: transparent; border: none; font-size: 16px; "
            f"font-weight: 600; color: {color};"
        )

    def enterEvent(self, event) -> None:
        self._hovered = True
        self._sync_forget()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._sync_forget()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        self._on_select()
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        self._on_open()
        super().mouseDoubleClickEvent(event)


class StartupDialog(QDialog):
    """Home screen: New catalog, Open catalog, and recents by name."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("homeScreen")
        self.setWindowTitle("Triage")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.setStyleSheet(_HOME_STYLE)
        self.setMinimumSize(680, 420)
        self.path: Path | None = None
        self.created_new = False

        entries = home_recent_entries()

        root = QHBoxLayout(self)
        root.setContentsMargins(36, 32, 36, 32)
        root.setSpacing(28)

        left = QVBoxLayout()
        left.setSpacing(10)

        brand = QHBoxLayout()
        brand.setSpacing(12)
        icon_file = icon_path()
        if icon_file is not None:
            icon_lbl = QLabel()
            pix = QPixmap(str(icon_file))
            if not pix.isNull():
                icon_lbl.setPixmap(
                    pix.scaled(40, 40, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                )
                brand.addWidget(icon_lbl, alignment=Qt.AlignVCenter)
        title = QLabel("Triage")
        title.setObjectName("homeTitle")
        brand.addWidget(title, alignment=Qt.AlignVCenter)
        brand.addStretch(1)
        left.addLayout(brand)
        left.addSpacing(28)

        new_btn = QPushButton("New catalog")
        new_btn.setObjectName("homeNew")
        new_btn.setCursor(Qt.PointingHandCursor)
        new_btn.clicked.connect(self._create)
        new_btn.setAutoDefault(False)
        self._new_btn = new_btn
        left.addWidget(new_btn, alignment=Qt.AlignLeft)

        open_btn = QPushButton("Open catalog…")
        open_btn.setObjectName("homeOpen")
        open_btn.setCursor(Qt.PointingHandCursor)
        open_btn.setFlat(True)
        open_btn.clicked.connect(self._browse)
        open_btn.setAutoDefault(False)
        left.addWidget(open_btn, alignment=Qt.AlignLeft)

        blurb = QLabel(
            "Start a triage. Ratings live in a catalog; media stays where it is."
        )
        blurb.setObjectName("homeBlurb")
        blurb.setWordWrap(True)
        left.addWidget(blurb)
        left.addStretch(1)

        rule = QFrame()
        rule.setObjectName("homeRule")
        rule.setFrameShape(QFrame.VLine)
        rule.setFrameShadow(QFrame.Plain)

        right = QVBoxLayout()
        right.setSpacing(8)
        heading = QLabel("RECENTS")
        heading.setObjectName("homeRecentsHeading")
        right.addWidget(heading)

        recent_list = QListWidget()
        recent_list.setObjectName("homeRecents")
        recent_list.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        recent_list.setContextMenuPolicy(Qt.CustomContextMenu)
        recent_list.itemActivated.connect(self._open_recent)
        recent_list.currentItemChanged.connect(self._on_recent_sel)
        recent_list.customContextMenuRequested.connect(self._recent_context_menu)
        self._recent_list = recent_list
        right.addWidget(recent_list, stretch=1)

        self._forget_shortcut = QShortcut(QKeySequence.Delete, recent_list)
        self._forget_shortcut.setContext(Qt.WidgetShortcut)
        self._forget_shortcut.activated.connect(self._forget_current_recent)

        self._loc = QLabel("")
        self._loc.setObjectName("homeLoc")
        right.addWidget(self._loc)

        if entries:
            for entry in entries:
                self._add_recent_item(entry)
            recent_list.setCurrentRow(0)
            new_btn.setDefault(False)
            recent_list.setFocus()
            self._on_recent_sel(recent_list.currentItem(), None)
        else:
            empty = QListWidgetItem("None yet")
            empty.setFlags(Qt.NoItemFlags)
            recent_list.addItem(empty)
            new_btn.setDefault(True)
            new_btn.setFocus()

        root.addLayout(left, 0)
        root.addWidget(rule)
        root.addLayout(right, 1)

    def _add_recent_item(self, entry: HomeRecentEntry) -> QListWidgetItem:
        label = recent_catalog_label(
            entry.path,
            missing=entry.missing,
            drive_offline=entry.drive_offline,
        )
        # Empty item text: QListWidget still paints item.text() under the
        # custom row widget, which doubled the catalog name.
        item = QListWidgetItem()
        item.setData(Qt.UserRole, entry.path)
        item.setData(_HOME_ROLE_MISSING, entry.missing)
        item.setData(_HOME_ROLE_DRIVE_OFFLINE, entry.drive_offline)
        self._recent_list.addItem(item)
        row = HomeRecentRow(
            label,
            missing=entry.missing,
            on_select=lambda it=item: self._recent_list.setCurrentItem(it),
            on_open=lambda it=item: self._open_recent(it),
            on_forget=lambda it=item: self._forget_recent_item(it),
            on_menu=lambda pos, it=item: self._recent_context_menu_for_item(it),
        )
        item.setSizeHint(row.sizeHint())
        self._recent_list.setItemWidget(item, row)
        return item

    def _sync_recent_row_chrome(self) -> None:
        current = self._recent_list.currentItem()
        for row in range(self._recent_list.count()):
            item = self._recent_list.item(row)
            widget = self._recent_list.itemWidget(item)
            if isinstance(widget, HomeRecentRow):
                widget.set_selected(item is current)

    def _recent_context_menu_for_item(self, item: QListWidgetItem) -> None:
        if item is None:
            return
        pos = self._recent_list.visualItemRect(item).center()
        self._recent_context_menu(pos)

    def _apply_missing_selection_style(self, missing: bool) -> None:
        flag = "true" if missing else "false"
        if self._recent_list.property("missingSelected") == flag:
            return
        self._recent_list.setProperty("missingSelected", flag)
        style = self._recent_list.style()
        style.unpolish(self._recent_list)
        style.polish(self._recent_list)
        self._recent_list.update()

    def _on_recent_sel(
        self,
        current: QListWidgetItem | None,
        _previous: QListWidgetItem | None = None,
    ) -> None:
        self._sync_recent_row_chrome()
        if current is None or not (current.flags() & Qt.ItemIsEnabled):
            self._loc.setText("")
            self._apply_missing_selection_style(False)
            return
        path = current.data(Qt.UserRole)
        missing = bool(current.data(_HOME_ROLE_MISSING))
        drive_offline = bool(current.data(_HOME_ROLE_DRIVE_OFFLINE))
        self._apply_missing_selection_style(missing)
        if path is None:
            self._loc.setText("")
            return
        if missing:
            self._loc.setText(recent_catalog_missing_hint(drive_offline=drive_offline))
        else:
            self._loc.setText(project_location_label(Path(path)))

    def _open_recent(self, item: QListWidgetItem) -> None:
        path = item.data(Qt.UserRole)
        if path is None:
            return
        if item.data(_HOME_ROLE_MISSING):
            self._open_missing(
                Path(path),
                drive_offline=bool(item.data(_HOME_ROLE_DRIVE_OFFLINE)),
            )
            return
        self._choose(Path(path), created=False)

    def _recent_context_menu(self, pos) -> None:
        item = self._recent_list.itemAt(pos)
        if (
            item is None
            or not (item.flags() & Qt.ItemIsEnabled)
            or item.data(Qt.UserRole) is None
        ):
            return
        menu = QMenu(self)
        remove = menu.addAction("Remove from recents")
        chosen = menu.exec(self._recent_list.mapToGlobal(pos))
        if chosen == remove:
            self._forget_recent_item(item)

    def _forget_current_recent(self) -> None:
        item = self._recent_list.currentItem()
        if (
            item is None
            or not (item.flags() & Qt.ItemIsEnabled)
            or item.data(Qt.UserRole) is None
        ):
            return
        self._forget_recent_item(item)

    def _forget_recent_item(self, item: QListWidgetItem) -> None:
        path = item.data(Qt.UserRole)
        if path is None:
            return
        remove_recent_catalog_path(Path(path))
        row = self._recent_list.row(item)
        self._recent_list.takeItem(row)
        if self._recent_list.count() == 0:
            empty = QListWidgetItem("None yet")
            empty.setFlags(Qt.NoItemFlags)
            self._recent_list.addItem(empty)
            self._loc.setText("")
            self._apply_missing_selection_style(False)
            self._new_btn.setDefault(True)
            self._new_btn.setFocus()

    def _open_missing(self, path: Path, *, drive_offline: bool) -> None:
        action = prompt_missing_catalog(self, path, drive_offline=drive_offline)
        if action == "retry":
            invalidate_availability(path)
            if path_is_file_quick(path, use_cache=False):
                self._choose(path, created=False)
            else:
                QMessageBox.information(
                    self,
                    "Catalog missing",
                    f"Still can't reach {project_display_name(path)}.",
                )
        elif action == "browse":
            self._browse()
        elif action == "remove":
            item = self._recent_list.currentItem()
            stored = item.data(Qt.UserRole) if item is not None else None
            if stored is not None and Path(stored) == Path(path):
                self._forget_recent_item(item)
            else:
                remove_recent_catalog_path(path)

    def _choose(self, path: Path, *, created: bool) -> None:
        self.path = path
        self.created_new = created
        self.accept()

    def _create(self) -> None:
        path = create_project_folder(self)
        if path is not None:
            self._choose(path, created=True)

    def _browse(self) -> None:
        path = prompt_open_catalog(self)
        if path is not None:
            self._choose(path, created=False)


def documents_dir() -> Path:
    """User Documents folder when present; otherwise home."""
    docs = Path.home() / "Documents"
    if docs.is_dir():
        return docs
    return Path.home()


def create_project_folder(parent: QWidget | None = None) -> Path | None:
    """Ask for catalog name + location (default Documents); return triage.db path."""
    dlg = CreateProjectDialog(parent)
    if dlg.exec() != QDialog.Accepted or dlg.db_path is None:
        return None
    return dlg.db_path


class CreateProjectDialog(QDialog):
    """Name a catalog folder under Documents (or a custom parent)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("New catalog")
        self.setMinimumWidth(480)
        self.setStyleSheet("QDialog { }")  # block home-screen stylesheet leak
        self.db_path: Path | None = None

        layout = QVBoxLayout(self)
        hint = QLabel(
            "Creates a folder. Media stays where it is. "
            "Ratings go in the catalog; exports under export/."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #444;")
        layout.addWidget(hint)
        form = QFormLayout()
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("MyDoc")
        form.addRow("Name:", self.name_edit)

        self.location_edit = QLineEdit(str(documents_dir()))
        form.addRow(
            "Location:",
            _dir_browse_row(self, self.location_edit, "Catalog location"),
        )
        layout.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Create")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.name_edit.setFocus()

    def _accept(self) -> None:
        name = self.name_edit.text().strip()
        location = self.location_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "Catalog name", "Enter a name.")
            return
        if any(sep in name for sep in ("/", "\\")) or name in (".", ".."):
            QMessageBox.warning(
                self,
                "Catalog name",
                "Use a simple folder name without path separators.",
            )
            return
        if not location:
            QMessageBox.warning(self, "Location", "Choose where to create the catalog.")
            return

        parent = Path(location)
        plan = plan_create_catalog(parent, name)
        if plan.kind == "open_existing":
            answer = QMessageBox.question(
                self,
                "Catalog exists",
                f"A catalog already exists in:\n{plan.root}\n\nOpen it instead?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if answer != QMessageBox.Yes:
                return
            self.db_path = plan.db_path
            self.accept()
            return
        if plan.kind == "not_a_folder":
            QMessageBox.warning(
                self,
                "Catalog location",
                f"That path is a file, not a folder:\n{plan.root}",
            )
            return
        if plan.kind == "recreate_missing_recent":
            extra = _format_leftover_names(plan.leftovers)
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Catalog not on disk")
            box.setText(f"Can't find “{name}” on disk")
            box.setInformativeText(
                f"A recent catalog was at:\n{plan.root}\n\n"
                "Creating it starts empty at that location. "
                "If you moved the folder, cancel and use Open catalog… instead."
                + extra
            )
            create_btn = box.addButton(
                "Create empty catalog", QMessageBox.AcceptRole
            )
            box.addButton(QMessageBox.Cancel)
            box.setDefaultButton(box.button(QMessageBox.Cancel))
            box.exec()
            if box.clickedButton() != create_btn:
                return
        elif plan.kind == "folder_exists":
            extra = _format_leftover_names(plan.leftovers)
            if extra:
                info = (
                    f"The folder already exists:\n{plan.root}"
                    f"{extra}\n\nCreate a catalog here anyway?"
                )
            else:
                info = (
                    f"The folder already exists:\n{plan.root}\n\n"
                    "Create a catalog inside it?"
                )
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Folder exists")
            box.setText(f"“{name}” already exists")
            box.setInformativeText(info)
            create_btn = box.addButton("Create here", QMessageBox.AcceptRole)
            box.addButton(QMessageBox.Cancel)
            box.setDefaultButton(box.button(QMessageBox.Cancel))
            box.exec()
            if box.clickedButton() != create_btn:
                return

        try:
            parent.mkdir(parents=True, exist_ok=True)
            self.db_path = ensure_project_layout(plan.root)
            invalidate_availability(self.db_path)
        except OSError as exc:
            QMessageBox.warning(
                self,
                "New catalog",
                f"Could not create catalog folder:\n{exc}",
            )
            return
        self.accept()


class FFmpegSetupDialog(QDialog):
    """Modal when FFmpeg is missing — install via winget or continue limited."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("FFmpeg setup")
        self.setMinimumWidth(480)
        self._worker: _WingetInstallWorker | None = None
        layout = QVBoxLayout(self)
        self.header = QLabel(
            "Waveforms, crop selections, and Encode (DNxHR) need a system FFmpeg install.\n"
            "You can still watch and rate clips without it (VLC is separate)."
        )
        self.header.setWordWrap(True)
        layout.addWidget(self.header)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color: #555;")
        layout.addWidget(self.status)

        btn_row = QHBoxLayout()
        self.btn_winget = QPushButton("Install with winget")
        self.btn_winget.setEnabled(winget_available())
        self.btn_winget.setDefault(True)
        self.btn_winget.clicked.connect(self._install)
        btn_row.addWidget(self.btn_winget)

        btn_recheck = QPushButton("Re-check PATH")
        btn_recheck.clicked.connect(self._recheck)
        btn_row.addWidget(btn_recheck)

        btn_copy = QPushButton("Copy install command")
        btn_copy.clicked.connect(self._copy_cmd)
        btn_row.addWidget(btn_copy)
        layout.addLayout(btn_row)

        if not winget_available():
            self.status.setText(
                "winget not found. Install FFmpeg manually, add it to PATH, "
                "then click Re-check PATH or restart the app."
            )

        buttons = QDialogButtonBox()
        cont = buttons.addButton("Close", QDialogButtonBox.AcceptRole)
        cont.clicked.connect(self.accept)
        layout.addWidget(buttons)
        self._recheck(silent=True)

    def _copy_cmd(self) -> None:
        QApplication.clipboard().setText("winget install --id Gyan.FFmpeg -e")
        self.status.setText("Copied: winget install --id Gyan.FFmpeg -e")

    def _recheck(self, silent: bool = False) -> None:
        refresh_ffmpeg_cache()
        path = resolve_ffmpeg()
        if path:
            self.status.setText(f"Found FFmpeg:\n{path}")
            return
        if silent:
            self.status.setText("FFmpeg was not found on PATH.")
        else:
            self.status.setText(
                "Still not found. If you just installed, restart Triage "
                "so Windows PATH updates apply."
            )

    def _install(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        answer = QMessageBox.question(
            self,
            "Install FFmpeg",
            "Triage will ask Windows (winget) to install FFmpeg (Gyan.FFmpeg).\n"
            "This installs third-party software on your machine and accepts\n"
            "winget’s package and source agreements for that install.\n\n"
            "Continue?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if answer != QMessageBox.Yes:
            return
        self.btn_winget.setEnabled(False)
        self.status.setText("Running winget install — this may take a few minutes…")
        self._worker = _WingetInstallWorker(install_ffmpeg_via_winget, self)
        self._worker.finished_ok.connect(self._on_install_finished)
        self._worker.start()

    def _on_install_finished(self, ok: bool, message: str) -> None:
        self.status.setText(message)
        self.btn_winget.setEnabled(winget_available())
        if ok and ffmpeg_available():
            QMessageBox.information(self, "FFmpeg ready", message)
            self.accept()
        elif ok:
            QMessageBox.information(
                self,
                "Restart required",
                message,
            )


class VlcSetupDialog(QDialog):
    """Modal when VLC / libVLC is missing — install via winget or continue."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("VLC setup")
        self.setMinimumWidth(480)
        self._worker: _WingetInstallWorker | None = None
        layout = QVBoxLayout(self)
        self.header = QLabel(
            "Playback needs a system VLC install — especially for phone/camera HEVC.\n"
            "Without VLC you can still browse the catalog, but clips will not play."
        )
        self.header.setWordWrap(True)
        layout.addWidget(self.header)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color: #555;")
        layout.addWidget(self.status)

        btn_row = QHBoxLayout()
        self.btn_winget = QPushButton("Install with winget")
        self.btn_winget.setEnabled(winget_available())
        self.btn_winget.setDefault(True)
        self.btn_winget.clicked.connect(self._install)
        btn_row.addWidget(self.btn_winget)

        btn_web = QPushButton("Open videolan.org")
        btn_web.clicked.connect(self._open_web)
        btn_row.addWidget(btn_web)

        btn_recheck = QPushButton("Re-check")
        btn_recheck.clicked.connect(self._recheck)
        btn_row.addWidget(btn_recheck)

        btn_copy = QPushButton("Copy install command")
        btn_copy.clicked.connect(self._copy_cmd)
        btn_row.addWidget(btn_copy)
        layout.addLayout(btn_row)

        if not winget_available():
            self.status.setText(
                "winget not found. Install VLC from videolan.org, "
                "then click Re-check or restart the app."
            )

        buttons = QDialogButtonBox()
        cont = buttons.addButton("Close", QDialogButtonBox.AcceptRole)
        cont.clicked.connect(self.accept)
        layout.addWidget(buttons)
        self._recheck(silent=True)

    def _copy_cmd(self) -> None:
        QApplication.clipboard().setText("winget install --id VideoLAN.VLC -e")
        self.status.setText("Copied: winget install --id VideoLAN.VLC -e")

    def _open_web(self) -> None:
        QDesktopServices.openUrl(QUrl("https://www.videolan.org/"))

    def _recheck(self, silent: bool = False) -> None:
        refresh_vlc_cache()
        if vlc_available():
            self.status.setText("VLC / libVLC is available.")
            return
        if silent:
            self.status.setText("VLC was not found (libVLC).")
        else:
            self.status.setText(
                "Still not found. If you just installed, restart Triage "
                "so Windows can find libVLC."
            )

    def _install(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        answer = QMessageBox.question(
            self,
            "Install VLC",
            "Triage will ask Windows (winget) to install VLC (VideoLAN.VLC).\n"
            "This installs third-party software on your machine and accepts\n"
            "winget’s package and source agreements for that install.\n\n"
            "Continue?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if answer != QMessageBox.Yes:
            return
        self.btn_winget.setEnabled(False)
        self.status.setText("Running winget install — this may take a few minutes…")
        self._worker = _WingetInstallWorker(install_vlc_via_winget, self)
        self._worker.finished_ok.connect(self._on_install_finished)
        self._worker.start()

    def _on_install_finished(self, ok: bool, message: str) -> None:
        self.status.setText(message)
        self.btn_winget.setEnabled(winget_available())
        if ok and vlc_available():
            QMessageBox.information(self, "VLC ready", message)
            self.accept()
        elif ok:
            QMessageBox.information(
                self,
                "Restart required",
                message,
            )


class RelinkPathsDialog(QDialog):
    """Remap absolute path prefixes after a drive letter / folder move."""

    def __init__(
        self,
        catalog: Catalog,
        parent: QWidget | None = None,
        *,
        seed_old: str | None = None,
        example_path: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Files moved? Relink…")
        self.setMinimumWidth(520)
        self._catalog = catalog
        self.updated_count = 0

        paths = catalog.get_paths()
        if seed_old and str(seed_old).strip():
            initial_old = str(seed_old).strip()
        elif paths is not None:
            initial_old = str(paths.media)
        else:
            initial_old = ""

        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel(
                "Update stored paths when media still exists under a new "
                "drive letter or folder.\n"
                "Replace the shared prefix on matching catalog rows "
                "(and catalog folder settings)."
            )
        )
        if example_path:
            example = QLabel(f"Missing file:\n{example_path}")
            example.setStyleSheet("color: #8a6a2a;")
            example.setWordWrap(True)
            example.setTextInteractionFlags(Qt.TextSelectableByMouse)
            layout.addWidget(example)

        form = QFormLayout()
        self.old_edit = QLineEdit(initial_old)
        self.new_edit = QLineEdit("")
        form.addRow("Old prefix:", _dir_browse_row(self, self.old_edit, "Old folder"))
        form.addRow("New prefix:", _dir_browse_row(self, self.new_edit, "New folder"))
        layout.addLayout(form)

        self.preview = QLabel("")
        self.preview.setStyleSheet("color: #555;")
        layout.addWidget(self.preview)
        self.old_edit.textChanged.connect(self._update_preview)
        self.new_edit.textChanged.connect(self._update_preview)
        self._update_preview()

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _update_preview(self) -> None:
        old = self.old_edit.text().strip()
        if not old:
            self.preview.setText("Enter an old prefix to preview matches.")
            return
        n = self._catalog.count_paths_with_prefix(old)
        self.preview.setText(f"{n} media path(s) match this prefix.")

    def _accept(self) -> None:
        old = self.old_edit.text().strip()
        new = self.new_edit.text().strip()
        if not old or not new:
            QMessageBox.warning(self, "Relink", "Both prefixes are required.")
            return
        n = self._catalog.count_paths_with_prefix(old)
        if n == 0:
            QMessageBox.information(
                self, "Relink", "No media paths match the old prefix."
            )
            return
        try:
            self.updated_count = self._catalog.remap_path_prefix(old, new)
        except ValueError as exc:
            QMessageBox.warning(self, "Relink", str(exc))
            return
        except Exception as exc:  # noqa: BLE001 — surface unexpected DB failures
            QMessageBox.warning(
                self,
                "Relink",
                f"Could not remap paths:\n{exc}",
            )
            return
        self.accept()


class ProjectPathsDialog(QDialog):
    """Configure linked media + export folders for a catalog."""

    def __init__(
        self,
        catalog: Catalog,
        parent: QWidget | None = None,
        *,
        defaults: ProjectPaths | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Media and Export Settings")
        self.setMinimumWidth(520)
        self.catalog = catalog

        existing = catalog.get_paths()
        seed = existing or defaults or default_project_paths(catalog.db_path.parent)

        layout = QVBoxLayout(self)

        layout.addWidget(QLabel("Media"))
        import_form = QFormLayout()
        self.media_edit = QLineEdit(str(seed.media))
        import_form.addRow(
            "Linked folder:",
            _dir_browse_row(self, self.media_edit, "Linked media folder"),
        )
        layout.addLayout(import_form)
        media_hint = QLabel("Media stays where it is.")
        media_hint.setStyleSheet("color: #666;")
        media_hint.setWordWrap(True)
        layout.addWidget(media_hint)

        layout.addWidget(QLabel("Export"))
        export_form = QFormLayout()
        self.selects_edit = QLineEdit(str(seed.selects))
        self.encode_edit = QLineEdit(str(seed.encode))
        export_form.addRow(
            "Selects folder:",
            _dir_browse_row(self, self.selects_edit, "Selects folder"),
        )
        export_form.addRow(
            "Encode (DNxHR):",
            _dir_browse_row(self, self.encode_edit, "Encode folder"),
        )
        self.audio_format_combo = QComboBox()
        current_fmt = catalog.get_audio_crop_format()
        for fmt in AUDIO_CROP_FORMATS:
            label = "WAV (PCM)" if fmt == "wav" else "M4A (AAC/copy)"
            self.audio_format_combo.addItem(label, fmt)
        idx = self.audio_format_combo.findData(current_fmt)
        if idx >= 0:
            self.audio_format_combo.setCurrentIndex(idx)
        export_form.addRow("Audio format:", self.audio_format_combo)

        profiles = catalog.get_encode_profiles()
        profile_labels = {
            "lb": "DNXHR LB",
            "sq": "DNXHR SQ",
            "hq": "DNXHR HQ",
            "hqx": "DNXHR HQX (10-bit)",
        }
        self.hero_profile_combo = QComboBox()
        self.keep_profile_combo = QComboBox()
        for key in ENCODE_PROFILE_KEYS:
            label = profile_labels.get(key, key.upper())
            self.hero_profile_combo.addItem(label, key)
            self.keep_profile_combo.addItem(label, key)
        for combo, status in (
            (self.hero_profile_combo, "hero"),
            (self.keep_profile_combo, "keep"),
        ):
            idx = combo.findData(profiles[status])
            if idx >= 0:
                combo.setCurrentIndex(idx)
        export_form.addRow("Hero quality:", self.hero_profile_combo)
        export_form.addRow("Keep quality:", self.keep_profile_combo)
        layout.addLayout(export_form)
        layout.addWidget(
            HintChevron(
                "About quality",
                "Used on the next Encode. Existing DNxHR files stay as they are.",
            )
        )

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _accept(self) -> None:
        media = self.media_edit.text().strip()
        selects = self.selects_edit.text().strip()
        resolve = self.encode_edit.text().strip()
        if not media:
            QMessageBox.warning(
                self, "Linked media", "Choose a folder for linked media."
            )
            return
        if not selects:
            QMessageBox.warning(self, "Selects folder", "Choose a selects folder.")
            return
        if not resolve:
            QMessageBox.warning(self, "Encode folder", "Choose an encode folder.")
            return

        paths = ProjectPaths(
            media=Path(media),
            selects=Path(selects),
            encode=Path(resolve),
        )
        if not _confirm_export_dirs_outside_project(
            self,
            self.catalog.db_path.parent,
            [
                ("Selects", paths.selects),
                ("Encode", paths.encode),
            ],
        ):
            return
        for d in (paths.media, paths.selects, paths.encode):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                QMessageBox.warning(
                    self,
                    "Folder error",
                    f"Could not create {d}:\n{exc}",
                )
                return

        self.catalog.set_paths(paths)
        fmt = self.audio_format_combo.currentData()
        if fmt:
            self.catalog.set_audio_crop_format(str(fmt))
        hero = self.hero_profile_combo.currentData()
        keep = self.keep_profile_combo.currentData()
        if hero and keep:
            self.catalog.set_encode_profiles(hero=str(hero), keep=str(keep))
        self.accept()


class ResetTriageDialog(QDialog):
    """Guarded reset — backup first, then type the catalog name to confirm."""

    def __init__(
        self,
        catalog: Catalog,
        catalog_path: Path,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.catalog = catalog
        self.catalog_path = Path(catalog_path)
        self.project_name = self.catalog_path.parent.name
        self.confirmed = False
        self._backed_up = False

        self.setWindowTitle("Reset triage")
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        title = QLabel("Clear all ratings and crop selections")
        title_font = title.font()
        title_font.setBold(True)
        title_font.setPointSize(title_font.pointSize() + 1)
        title.setFont(title_font)
        layout.addWidget(title)

        body = QLabel(
            "Clip and crop ratings go back to unreviewed. Draft crop marks "
            "are removed.\n\n"
            "Media files, cropped files on disk, and catalog rows stay put.\n"
            "A catalog backup is written to backups/ when you confirm."
        )
        body.setWordWrap(True)
        body.setStyleSheet("color: #444;")
        layout.addWidget(body)

        form = QFormLayout()
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText(self.project_name)
        self.name_edit.textChanged.connect(self._update_ok)
        form.addRow(f"Type “{self.project_name}” to confirm:", self.name_edit)
        layout.addLayout(form)

        backup_row = QHBoxLayout()
        self.btn_backup = QPushButton("Back up now")
        self.btn_backup.clicked.connect(self._backup_first)
        backup_row.addWidget(self.btn_backup)
        backup_row.addStretch()
        layout.addLayout(backup_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.btn_ok = buttons.button(QDialogButtonBox.Ok)
        self.btn_ok.setText("Reset")
        self.btn_ok.setEnabled(False)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.name_edit.setFocus()
        self._update_ok()

    def _update_ok(self) -> None:
        self.btn_ok.setEnabled(self.name_edit.text().strip() == self.project_name)

    def _backup_first(self) -> None:
        dest = self._run_backup()
        if dest is None:
            return
        QMessageBox.information(
            self,
            "Backup complete",
            f"Catalog copied to:\n{dest}",
        )

    def _run_backup(self) -> Path | None:
        try:
            dest = self.catalog.backup_to()
        except OSError as exc:
            QMessageBox.warning(self, "Backup failed", str(exc))
            return None
        self._backed_up = True
        self.btn_backup.setEnabled(False)
        self.btn_backup.setText("Backed up")
        return dest

    def _accept(self) -> None:
        if self.name_edit.text().strip() != self.project_name:
            QMessageBox.warning(
                self,
                "Confirm catalog name",
                f"Type “{self.project_name}” exactly to continue.",
            )
            return
        if not self._backed_up and self._run_backup() is None:
            return
        self.confirmed = True
        self.accept()


@dataclass
class StartupResult:
    path: Path
    created_new: bool


def resolve_startup(
    argv: list[str],
) -> StartupResult | None:
    """Resolve catalog path from CLI (file or project folder) or home screen."""
    from triage.db import Catalog

    cli_path: Path | None = None
    if len(argv) > 1 and not argv[1].startswith("-"):
        raw = Path(argv[1]).expanduser()
        cli_path = catalog_path_from_user_choice(raw, walk_up=False) or raw

    created_new = False
    while True:
        if cli_path is not None:
            path = cli_path
            cli_path = None
        else:
            dlg = StartupDialog()
            if dlg.exec() != QDialog.Accepted or dlg.path is None:
                return None
            path = dlg.path
            created_new = dlg.created_new

        if not path_is_file_quick(path, use_cache=False):
            QMessageBox.warning(
                None,
                "Catalog not found",
                f"Catalog not found or missing:\n{path}",
            )
            continue

        try:
            probe = Catalog(path)
            probe.close()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                None,
                "Could not open catalog",
                f"Could not open catalog:\n{path}\n\n{exc}",
            )
            continue

        return StartupResult(path=path, created_new=created_new)
