"""Application entrypoint."""

from __future__ import annotations

import logging
import sys

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from triage.db import Catalog, apply_default_paths
from triage.dialogs import resolve_startup, set_last_catalog_path
from triage.logging_setup import configure_logging
from triage.main_window import MainWindow
from triage.resources import icon_path


_LOG = logging.getLogger("triage")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    configure_logging()
    app = QApplication(argv)
    app.setApplicationName("Triage")
    app.setOrganizationName("triage")

    icon_file = icon_path()
    if icon_file is not None:
        app.setWindowIcon(QIcon(str(icon_file)))

    startup = resolve_startup(argv)
    if startup is None:
        return 0

    catalog_path = startup.path
    try:
        catalog = Catalog(catalog_path)
    except Exception as exc:  # noqa: BLE001
        _LOG.exception("Catalog open failed: %s", catalog_path)
        QMessageBox.critical(
            None,
            "Catalog error",
            f"Could not open catalog:\n{catalog_path}\n\n{exc}",
        )
        return 1

    set_last_catalog_path(catalog_path)
    apply_default_paths(catalog)

    window = MainWindow(
        catalog,
        catalog_path,
        created_new=startup.created_new,
    )
    if icon_file is not None:
        window.setWindowIcon(QIcon(str(icon_file)))
    window.show()

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
