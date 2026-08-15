"""Background QThread workers for scan, crop, encode, peaks, and winget installs.

Scan/crop/peaks open a short-lived Catalog, write, then close. EncodeWorker
does not open the catalog (filesystem only). After scan/crop, MainWindow
reopens its long-lived Catalog so UI reads see committed writes. Peaks are
WAL upserts consumed from the worker payload — no reopen. Do not start a
second scan/crop/encode while one is running. PeaksWorker is not a writer
guard: triage may run concurrently (WAL).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget

from triage.capabilities import media_capabilities
from triage.cropping import CropRange
from triage.db import Catalog, CroppedFileRecord, MediaItem
from triage.encoding import EncodeResult, encode_batch
from triage.exporting import CopyResult, copy_select_item
from triage.formatters import _fmt_clock, _kind_label
from triage.fsutil import path_is_file_quick
from triage.peaks import BIN_COUNT, extract_peaks
from triage.scanner import scan_into_catalog
from triage.tools import CancelledError


class ScanWorker(QThread):
    progress = Signal(int, int, str)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self, catalog_path: Path, paths: list[Path]) -> None:
        super().__init__()
        self.catalog_path = catalog_path
        self.paths = paths
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        catalog: Catalog | None = None
        try:
            catalog = Catalog(self.catalog_path)

            def on_progress(i: int, total: int, path: Path) -> None:
                self.progress.emit(i, total, str(path))

            result = scan_into_catalog(
                catalog,
                self.paths,
                progress=on_progress,
                should_cancel=lambda: self._cancel,
            )
            self.finished_ok.emit(result)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))
        finally:
            if catalog is not None:
                catalog.close()


class EncodeWorker(QThread):
    progress = Signal(int, int, str)
    file_written = Signal(int, str)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        items: list[MediaItem],
        encode_dir: Path,
        parents: dict[int, MediaItem],
        *,
        overwrite: bool = False,
        skip_existing: bool = False,
        timeout_sec: float = 0.0,
        profiles: dict[str, str] | None = None,
    ) -> None:
        super().__init__()
        self.items = items
        self.encode_dir = encode_dir
        self.parents = parents
        self.overwrite = overwrite
        self.skip_existing = skip_existing
        self.timeout_sec = timeout_sec
        self.profiles = profiles
        self._cancel = False
        self.encode_result: EncodeResult | None = None

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        try:

            def on_progress(i: int, total: int, item: MediaItem) -> None:
                self.progress.emit(i, total, item.display_name)

            def on_written(crop_id: int, dest: Path) -> None:
                self.file_written.emit(crop_id, str(dest))

            self.encode_result = encode_batch(
                self.items,
                self.encode_dir,
                parents=self.parents,
                progress=on_progress,
                should_cancel=lambda: self._cancel,
                overwrite=self.overwrite,
                skip_existing=self.skip_existing,
                timeout_sec=self.timeout_sec,
                on_written=on_written,
                profiles=self.profiles,
            )
            self.finished_ok.emit(self.encode_result)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))


@dataclass
class CropJob:
    """One source and the crop selections to write as cropped files."""

    parent: MediaItem
    ranges: list[CropRange] = field(default_factory=list)


class CropAllWorker(QThread):
    """Write the selects bag (copies + crops) in one sequential batch.

    The collision policy is decided once by the caller and applied to every
    file: ``overwrite=True`` replaces, ``overwrite=False`` leaves existing
    outputs alone (crops are adopted into the catalog). Nothing interrogates
    the user mid-batch.
    """

    progress = Signal(int, int, str)
    file_written = Signal(int, str)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        jobs: list[CropJob],
        selects_dir: Path,
        *,
        stills: list[MediaItem] | None = None,
        wholes: list[MediaItem] | None = None,
        also_encode: bool = False,
        encode_dir: Path | None = None,
        catalog_path: Path | None = None,
        overwrite: bool = False,
        timeout_sec: float = 0.0,
    ) -> None:
        super().__init__()
        self.jobs = jobs
        self.selects_dir = selects_dir
        self.stills = list(stills or [])
        self.wholes = list(wholes or [])
        self.also_encode = also_encode
        self.encode_dir = encode_dir
        self.catalog_path = catalog_path
        self.overwrite = overwrite
        self.timeout_sec = timeout_sec
        self._cancel = False
        self.encode_result: EncodeResult | None = None

    def cancel(self) -> None:
        self._cancel = True

    def _adopt_existing(
        self,
        catalog: Catalog,
        parent: MediaItem,
        spec: CropRange,
        dest: Path,
        audio_fmt: str,
    ) -> int:
        """Register a crop file that is already on disk without re-encoding it."""
        from triage.cropping import probe_output_duration_sec

        is_av = spec.extract_kind == "av"
        try:
            file_size = dest.stat().st_size
        except OSError:
            file_size = None
        duration = probe_output_duration_sec(dest)
        if duration is None:
            duration = max(0.0, (spec.out_ms - spec.in_ms) / 1000.0)
        mat = CroppedFileRecord(
            path=str(dest.resolve()),
            filename=dest.name,
            in_ms=spec.in_ms,
            out_ms=spec.out_ms,
            status=spec.status,
            extract_kind=spec.extract_kind,
            file_size=file_size,
            duration_sec=duration,
            width=parent.width if is_av else None,
            height=parent.height if is_av else None,
            fps=parent.fps if is_av else None,
            video_codec=parent.video_codec if is_av else None,
            audio_codec=parent.audio_codec,
            sample_rate=parent.sample_rate,
            audio_channels=parent.audio_channels,
            container="mov" if is_av else audio_fmt,
            has_audio=1 if not is_av else parent.has_audio,
        )
        return catalog.add_cropped_file(parent.id, mat)

    def run(self) -> None:
        catalog: Catalog | None = None
        try:
            assert self.catalog_path is not None
            from triage.cropping import (
                crop_filename,
                crop_range,
                find_orphan_crop_files,
                planned_crop_paths,
            )

            catalog = Catalog(self.catalog_path)
            audio_fmt = catalog.get_audio_crop_format()
            crop_result = EncodeResult()
            copy_result = CopyResult()
            new_ids: list[int] = []
            parent_ids: list[int] = []
            planned: list[Path] = []
            copy_items = [("still", i) for i in self.stills] + [
                ("whole", i) for i in self.wholes
            ]
            total = len(copy_items) + sum(len(job.ranges) for job in self.jobs)
            done = 0

            for kind, item in copy_items:
                if self._cancel:
                    break
                label = f"{kind} · {item.filename}"
                self.progress.emit(done, total, label)
                try:
                    outcome = copy_select_item(
                        item, self.selects_dir, overwrite=self.overwrite
                    )
                    if outcome == "copied":
                        copy_result.copied += 1
                    else:
                        copy_result.existing += 1
                except FileNotFoundError as exc:
                    copy_result.skipped += 1
                    copy_result.errors.append(str(exc))
                except OSError as exc:
                    copy_result.skipped += 1
                    copy_result.errors.append(f"{item.filename}: {exc}")
                done += 1
                self.progress.emit(done, total, label)

            for job in self.jobs:
                if self._cancel:
                    break
                parent = job.parent
                parent_ids.append(parent.id)
                done_keys: set[tuple[int, int, str]] = set()
                planned.extend(
                    planned_crop_paths(
                        parent,
                        job.ranges,
                        dest_dir=self.selects_dir,
                        audio_format=audio_fmt,
                    )
                )

                for spec in job.ranges:
                    if self._cancel:
                        break
                    label = (
                        f"{parent.filename} · {_kind_label(spec.extract_kind)} "
                        f"{_fmt_clock(spec.in_ms)}–{_fmt_clock(spec.out_ms)}"
                    )
                    self.progress.emit(done, total, label)  # bar stays behind work in flight
                    dest_dir = self.selects_dir
                    try:
                        dest = dest_dir / crop_filename(
                            parent, spec, audio_format=audio_fmt
                        )
                        if not self.overwrite and path_is_file_quick(dest):
                            mid = self._adopt_existing(
                                catalog, parent, spec, dest, audio_fmt
                            )
                            new_ids.append(mid)
                            done_keys.add(
                                (spec.in_ms, spec.out_ms, spec.extract_kind)
                            )
                            crop_result.existing += 1
                            done += 1
                            self.progress.emit(done, total, label)
                            continue
                        cropped = crop_range(
                            parent,
                            spec,
                            dest_dir,
                            overwrite=self.overwrite,
                            should_cancel=lambda: self._cancel,
                            audio_format=audio_fmt,
                            timeout_sec=self.timeout_sec,
                        )
                        is_av = cropped.extract_kind == "av"
                        mat = CroppedFileRecord(
                            path=str(cropped.path.resolve()),
                            filename=cropped.filename,
                            in_ms=cropped.in_ms,
                            out_ms=cropped.out_ms,
                            status=cropped.status,
                            extract_kind=cropped.extract_kind,
                            file_size=cropped.file_size,
                            duration_sec=cropped.duration_sec,
                            width=parent.width if is_av else None,
                            height=parent.height if is_av else None,
                            fps=parent.fps if is_av else None,
                            video_codec=parent.video_codec if is_av else None,
                            audio_codec=(
                                cropped.audio_codec
                                if cropped.audio_codec is not None
                                else parent.audio_codec
                            ),
                            sample_rate=parent.sample_rate,
                            audio_channels=parent.audio_channels,
                            container=(
                                cropped.container
                                if cropped.container is not None
                                else ("mov" if is_av else audio_fmt)
                            ),
                            has_audio=(
                                1
                                if cropped.extract_kind == "audio"
                                else parent.has_audio
                            ),
                        )
                        mid = catalog.add_cropped_file(parent.id, mat)
                        new_ids.append(mid)
                        done_keys.add((spec.in_ms, spec.out_ms, spec.extract_kind))
                        crop_result.ok += 1
                    except CancelledError:
                        break
                    except Exception as exc:  # noqa: BLE001
                        crop_result.failed += 1
                        crop_result.errors.append(
                            f"{parent.filename} "
                            f"{_fmt_clock(spec.in_ms)}–{_fmt_clock(spec.out_ms)}: {exc}"
                        )
                    done += 1
                    self.progress.emit(done, total, label)

                drafts = catalog.get_crop_selections(parent.id)
                remaining = [
                    d
                    for d in drafts
                    if (d.in_ms, d.out_ms, d.extract_kind) not in done_keys
                ]
                catalog.set_crop_selections(parent.id, remaining)

            orphans = [str(p) for p in find_orphan_crop_files(catalog, planned)]

            encode_result = None
            self.encode_result = None
            if self.also_encode and self.encode_dir is not None and new_ids:
                items = []
                for mid in new_ids:
                    item = catalog.get(mid)
                    if item and media_capabilities(item).encode_dnxhr:
                        items.append(item)
                parents = {job.parent.id: job.parent for job in self.jobs}
                crop_done = done
                encode_total = len(items)
                overall = crop_done + encode_total

                def on_written(crop_id: int, dest: Path) -> None:
                    self.file_written.emit(crop_id, str(dest))

                def on_encode_progress(i: int, _enc_total: int, item: MediaItem) -> None:
                    self.progress.emit(
                        crop_done + i,
                        overall,
                        f"Encode · {item.display_name}",
                    )

                if encode_total:
                    self.progress.emit(
                        crop_done, overall, "Encode (DNxHR)…"
                    )

                encode_result = encode_batch(
                    items,
                    self.encode_dir,
                    parents=parents,
                    progress=on_encode_progress,
                    should_cancel=lambda: self._cancel,
                    overwrite=self.overwrite,
                    skip_existing=not self.overwrite,
                    timeout_sec=self.timeout_sec,
                    on_written=on_written,
                    profiles=catalog.get_encode_profiles(),
                )
                self.encode_result = encode_result
            self.finished_ok.emit(
                {
                    "crop_result": crop_result,
                    "copy_result": copy_result,
                    "encode_result": encode_result,
                    "new_ids": new_ids,
                    "parent_ids": parent_ids,
                    "orphans": orphans,
                    "selects_dir": str(self.selects_dir),
                }
            )
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))
        finally:
            if catalog is not None:
                catalog.close()


class PeaksWorker(QThread):
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        catalog_path: Path,
        path: str,
        *,
        file_size: int | None,
        date_modified: float | None,
        duration_sec: float | None,
    ) -> None:
        super().__init__()
        self.catalog_path = catalog_path
        self.path = path
        self.file_size = file_size
        self.date_modified = date_modified
        self.duration_sec = duration_sec
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        catalog: Catalog | None = None
        try:
            peaks = extract_peaks(
                self.path,
                bin_count=BIN_COUNT,
                duration_sec=self.duration_sec,
                should_cancel=lambda: self._cancel,
            )
            if self._cancel:
                return
            catalog = Catalog(self.catalog_path)
            catalog.upsert_peaks(
                self.path,
                file_size=self.file_size,
                date_modified=self.date_modified,
                bin_count=BIN_COUNT,
                peaks=peaks,
            )
            self.finished_ok.emit(
                {
                    "path": self.path,
                    "bin_count": BIN_COUNT,
                    "peaks": peaks,
                }
            )
        except Exception as exc:  # noqa: BLE001
            if self._cancel:
                return
            self.failed.emit(str(exc))
        finally:
            if catalog is not None:
                catalog.close()


class _WingetInstallWorker(QThread):
    """Run a winget installer callable off the UI thread."""

    finished_ok = Signal(bool, str)

    def __init__(self, installer, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._installer = installer

    def run(self) -> None:
        try:
            ok, message = self._installer()
        except Exception as exc:  # noqa: BLE001
            self.finished_ok.emit(False, str(exc))
            return
        self.finished_ok.emit(ok, message)
