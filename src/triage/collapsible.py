"""Collapsible panel with optional QSettings-persisted expanded state."""

from __future__ import annotations

from PySide6.QtCore import QSettings, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

_SETTINGS_ORG = "triage"
_SETTINGS_APP = "Triage"


class CollapsiblePanel(QWidget):
    """Header chevron + title; body shown/hidden. Optional settings persistence."""

    toggled = Signal(bool)  # expanded

    def __init__(
        self,
        title: str,
        body: QWidget,
        *,
        settings_key: str | None = None,
        expanded: bool = True,
        vertical_handle: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._body = body
        self._settings_key = settings_key
        self._vertical_handle = vertical_handle

        if settings_key:
            settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
            stored = settings.value(f"collapse/{settings_key}", None)
            if stored is not None:
                expanded = str(stored).lower() in ("1", "true", "yes")

        self._toggle = QToolButton()
        self._toggle.setText(title)
        self._toggle.setCheckable(True)
        self._toggle.setChecked(expanded)
        self._toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._toggle.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self._toggle.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._toggle.setStyleSheet(
            "QToolButton { border: none; font-weight: bold; text-align: left; padding: 2px; }"
        )
        self._toggle.toggled.connect(self._on_toggled)

        self._body.setVisible(expanded)

        if vertical_handle:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(2)
            layout.addWidget(self._toggle)
            layout.addWidget(self._body, stretch=1)
        else:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(2)
            header = QFrame()
            header_row = QHBoxLayout(header)
            header_row.setContentsMargins(0, 0, 0, 0)
            header_row.addWidget(self._toggle)
            layout.addWidget(header)
            layout.addWidget(self._body)

    @property
    def body(self) -> QWidget:
        return self._body

    def is_expanded(self) -> bool:
        return self._toggle.isChecked()

    def set_expanded(self, expanded: bool) -> None:
        self._toggle.setChecked(expanded)

    def set_title(self, title: str) -> None:
        self._toggle.setText(title)

    def _on_toggled(self, expanded: bool) -> None:
        self._toggle.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self._body.setVisible(expanded)
        if self._settings_key:
            settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
            settings.setValue(f"collapse/{self._settings_key}", expanded)
        self.toggled.emit(expanded)


class HintChevron(QWidget):
    """Collapsed extra copy for a field. Title is the lure; body stays short."""

    def __init__(self, title: str, body: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("hintChevron")
        self._toggle = QToolButton()
        self._toggle.setText(title)
        self._toggle.setCheckable(True)
        self._toggle.setChecked(False)
        self._toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._toggle.setArrowType(Qt.RightArrow)
        self._toggle.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._toggle.setStyleSheet(
            "QToolButton { border: none; color: #666; text-align: left; "
            "padding: 0px; font-weight: normal; }"
        )
        self._toggle.toggled.connect(self._on_toggled)

        self._body = QLabel(body)
        self._body.setObjectName("hintChevronBody")
        self._body.setWordWrap(True)
        self._body.setStyleSheet("color: #666;")
        self._body.setVisible(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(self._toggle)
        layout.addWidget(self._body)

    def is_expanded(self) -> bool:
        return self._toggle.isChecked()

    def _on_toggled(self, expanded: bool) -> None:
        self._toggle.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self._body.setVisible(expanded)
