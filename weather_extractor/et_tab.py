"""Evapotranspiration tab: monthly basin-mean actual ET from OpenET and MODIS."""

from datetime import date
from importlib.util import find_spec
import os

from qgis.PyQt.QtCore import pyqtSignal
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
from qgis.core import QgsApplication, QgsProject, QgsSettings

from .et_processing import FIRST_YEAR, MODIS, OPENET, has_credentials, stored_project


PROJECT_KEY = "weather_extractor/ee_project"
CHECK_HINT = "Press 'Check available data' to see a point for each polygon on the map."
REGISTER_URL = "https://code.earthengine.google.com/register"


def earth_engine_library_paths():
    """Library folders of the Google Earth Engine plugin, enabled or not."""
    folders = [
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        os.path.join(QgsApplication.qgisSettingsDirPath(), "python", "plugins"),
    ]
    return [os.path.join(folder, "ee_plugin", "extlibs") for folder in folders]


def gee_plugin_installed():
    return find_spec("ee") is not None or any(os.path.isdir(path) for path in earth_engine_library_paths())


class EtTab(QWidget):
    checkRequested = pyqtSignal()
    checkInvalidated = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._checking = False
        self._check_layer_id = None
        column = QVBoxLayout(self)
        self.group = QGroupBox("Monthly evapotranspiration (area mean)")
        form = QFormLayout(self.group)

        last_year = max(FIRST_YEAR, date.today().year - 1)
        self.start_year = QSpinBox()
        self.end_year = QSpinBox()
        for spin in (self.start_year, self.end_year):
            spin.setRange(FIRST_YEAR, last_year)
        self.end_year.setValue(max(FIRST_YEAR, last_year - 1))
        self.start_year.setValue(max(FIRST_YEAR, self.end_year.value() - 4))
        self.start_year.setToolTip(f"From {FIRST_YEAR}")
        self.end_year.setToolTip("The latest months may not be published yet")
        period = QWidget()
        period_row = QHBoxLayout(period)
        period_row.setContentsMargins(0, 0, 0, 0)
        period_row.addWidget(self.start_year)
        period_row.addWidget(QLabel("to"))
        period_row.addWidget(self.end_year)
        period_row.addStretch(1)

        self.product_checks = {
            OPENET: QCheckBox("OpenET"),
            MODIS: QCheckBox("MODIS"),
        }
        self.product_checks[OPENET].setToolTip("OpenET ensemble actual ET (6 models, 30 m)")
        self.product_checks[MODIS].setToolTip("MOD16A2GF actual and potential ET (500 m)")
        products = QWidget()
        products_row = QHBoxLayout(products)
        products_row.setContentsMargins(0, 0, 0, 0)
        for check in self.product_checks.values():
            check.setChecked(True)
            products_row.addWidget(check)
        products_row.addStretch(1)

        saved = QgsSettings().value(PROJECT_KEY, "", type=str)
        self.project = QLineEdit(saved or stored_project())
        self.project.setPlaceholderText("Google Cloud project ID")
        self.project.setToolTip("Project set in Plugins > Google Earth Engine > Set Project")

        # A polygon layer may hold several areas of interest: one series for all, or one each.
        self.area_mode = QComboBox()
        self.area_mode.addItem("Whole area of interest (one series)", "whole")
        self.area_mode.addItem("Each polygon (one series per polygon)", "polygons")
        self.area_mode.setToolTip("Mean over the whole area, or over each polygon of tab 1")

        form.addRow("Period", period)
        form.addRow("Products", products)
        form.addRow("Area", self.area_mode)
        form.addRow("Google Earth Engine project", self.project)

        note = QLabel(
            "Monthly means over the area of tab 1, or over each of its polygons. Requires the Google "
            "Earth Engine plugin; Run shows the setup steps if something is missing."
        )
        note.setWordWrap(True)
        form.addRow(note)
        column.addWidget(self.group)

        # As in tabs 3 and 4: the polygons with ET data on the map, before any download.
        self.check_button = QPushButton("Check available data")
        self.check_button.setToolTip("Find the ET data of each polygon in the period, without downloading it")
        self.check_button.clicked.connect(self.checkRequested.emit)
        self.check_status = QLabel(CHECK_HINT)
        self.check_status.setWordWrap(True)
        self.only_selected = QCheckBox("Only polygons selected on the map")
        self.only_selected.setToolTip("Run downloads only the polygons selected on the map")
        self.only_selected.toggled.connect(self._update_counter)
        column.addWidget(self.check_button)
        column.addWidget(self.check_status)
        column.addWidget(self.only_selected)
        column.addStretch(1)

        self.counter = QLabel()
        self.run_button = QPushButton("Run")
        self.run_button.setToolTip("Download monthly evapotranspiration for the area of tab 1")
        footer = QHBoxLayout()
        footer.addWidget(self.counter, 1)
        footer.addWidget(self.run_button)
        column.addLayout(footer)

        # A new period, product, or area mode makes the last check obsolete.
        for spin in (self.start_year, self.end_year):
            spin.valueChanged.connect(self.invalidate)
        for check in self.product_checks.values():
            check.toggled.connect(self.invalidate)
        self.area_mode.currentIndexChanged.connect(self.invalidate)

    # -- Check of available data -------------------------------------------------

    def invalidate(self, *_):
        """The area, period, or products changed: the check layer no longer applies."""
        if self._check_layer_id is not None:
            self.check_status.setText("The area, period, or products changed. Check available data again.")
        self.check_status.setToolTip("")
        self.set_check_layer(None)
        self.checkInvalidated.emit()

    def set_checking(self, checking):
        self._checking = checking
        self.check_button.setText("Cancel check" if checking else "Check available data")
        self.group.setEnabled(not checking)
        if checking:
            self.check_status.setToolTip("")
            self.check_status.setText("Checking available data...")

    def set_check_progress(self, percentage, message):
        self.check_status.setText(f"{message} ({round(percentage)}%)")

    def set_check_result(self, headline, details):
        self.check_status.setText(headline)
        self.check_status.setToolTip(details)

    def set_check_layer(self, layer_id):
        """The check layer; 'Only polygons selected on the map' reads its selection."""
        layer = self._check_layer()
        if layer is not None:
            try:
                layer.selectionChanged.disconnect(self._update_counter)
            except (TypeError, RuntimeError):
                pass
        self._check_layer_id = layer_id
        layer = self._check_layer()
        if layer is not None:
            layer.selectionChanged.connect(self._update_counter)
        self._update_counter()

    def _check_layer(self):
        if not self._check_layer_id:
            return None
        return QgsProject.instance().mapLayer(self._check_layer_id)

    def has_check(self):
        return self._check_layer() is not None

    def selected_polygons(self):
        layer = self._check_layer()
        if layer is None:
            return []
        return [feature["polygon"] for feature in layer.selectedFeatures()]

    def _update_counter(self, *_):
        """Polygons the next Run downloads, as the 'Selected' counter of tabs 3 and 4."""
        layer = self._check_layer()
        if layer is None:
            self.counter.setText("")
            return
        total = layer.featureCount()
        if self.only_selected.isChecked():
            self.counter.setText(f"Selected: {len(self.selected_polygons()):,} of {total:,} polygon(s)")
        else:
            self.counter.setText(f"Selected: {total:,} polygon(s)")

    def get_settings(self):
        return {
            "start_year": self.start_year.value(),
            "end_year": self.end_year.value(),
            "products": [key for key, check in self.product_checks.items() if check.isChecked()],
            "area_mode": self.area_mode.currentData(),
            "project": self.project.text().strip(),
            # Only the polygons selected on the check layer; None means every polygon.
            "polygon_names": self.selected_polygons() if self.only_selected.isChecked() else None,
        }

    def save_project(self):
        QgsSettings().setValue(PROJECT_KEY, self.project.text().strip())

    def setup_status(self):
        """(installed, signed in, project entered), checked locally without network."""
        return gee_plugin_installed(), has_credentials(), bool(self.project.text().strip())

    def confirm_setup(self, purpose="Evapotranspiration data", action="Run"):
        """Explain the Google Earth Engine steps still missing; True when all are done.

        ``action`` names the button to press again ('Run' or 'Check available data').
        """
        status = self.setup_status()
        if all(status):
            self.save_project()
            return True
        installed, signed_in, has_project = status
        mark = {True: "✓", False: "✗"}
        message = QMessageBox(
            QMessageBox.Icon.Information,
            "Google Earth Engine setup",
            f"{purpose} come from Google Earth Engine. "
            f"Complete the steps marked ✗, then press {action} again.\n\n"
            f"{mark[installed]}  1. Install and enable the 'Google Earth Engine' plugin\n"
            "      (Plugins > Manage and Install Plugins).\n\n"
            f"{mark[signed_in]}  2. Sign in with your Google account in the plugin\n"
            "      (Plugins > Google Earth Engine > Sign-in).\n\n"
            f"{mark[has_project]}  3. Select your Google Cloud project in the plugin\n"
            "      (Plugins > Google Earth Engine > Set Project).\n"
            "      Then paste its ID in the 'Google Earth Engine\n"
            "      project' box of tab 5.\n\n"
            f"No Earth Engine access yet? Register a project at {REGISTER_URL}",
            QMessageBox.StandardButton.Ok,
            self,
        )
        manager = message.addButton("Open Plugin Manager", QMessageBox.ButtonRole.ActionRole) if not installed else None
        known = stored_project()
        use_known = (
            message.addButton(f"Use project '{known}'", QMessageBox.ButtonRole.AcceptRole)
            if known and not has_project
            else None
        )
        message.exec()
        clicked = message.clickedButton()
        if manager is not None and clicked == manager:
            from qgis.utils import iface

            iface.actionManagePlugins().trigger()
            return False
        if use_known is not None and clicked == use_known:
            self.project.setText(known)
            if all(self.setup_status()):
                self.save_project()
                return True
        return False

    def set_running(self, running):
        self.group.setEnabled(not running)
        self.check_button.setEnabled(not running)
        self.only_selected.setEnabled(not running)
