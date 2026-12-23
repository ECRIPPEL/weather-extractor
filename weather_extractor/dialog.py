from datetime import date
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo

from qgis.PyQt import sip
from qgis.PyQt.QtCore import Qt, QTimer, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsProject,
    QgsSettings,
    QgsVectorLayer,
)
from qgis.gui import QgsProjectionSelectionWidget

from .aoi_map_tool import AOIPolygonTool
from .et_tab import EtTab
from .hidroweb_tab import HidrowebTab
from .usgs_tab import UsgsTab


VECTOR_FILE_FILTER = (
    "Vector files (*.shp *.gpkg *.geojson *.json);;Shapefiles (*.shp);;"
    "GeoPackage (*.gpkg);;GeoJSON (*.geojson *.json)"
)
VECTOR_FILE_SUFFIXES = (".shp", ".gpkg", ".geojson", ".json")


TAB_AREA, TAB_GRIDDED, TAB_OBSERVED, TAB_ET = range(4)
# With a point of interest there is no area: these tabs need a polygon and are turned off.
POLYGON_TABS = (TAB_OBSERVED, TAB_ET)
# Grid size choices of tab 2 ({cell}: the cell size of the dataset). "points" needs a point
# file in tab 1 ('Load a point of interest'); the others need a polygon area.
GRID_CHOICES = [
    ("original", "Original grid ({cell})"),
    ("points", "Coordinate of interest"),
    ("centroids", "Centroid of polygons"),
    ("single", "Centroid of the area of interest"),
    ("block", "Custom grid"),
]
TAB_TITLES = ["1. Setup", "2. Gridded Data", "3. Observed Data", "4. Remote Sensing"]
# Sources of tab 3, by country: kind of observed data -> combo label. A new country is one more
# entry here, with its widget in observed_tabs.
OBSERVED_SOURCES = {
    "usgs": "United States: USGS, EPA, NOAA",
    "hidroweb": "Brazil: ANA",
}
OBSERVED_KEY = "weather_extractor/observed_source"
# Tooltips of the tab titles: what each tab downloads.
TAB_DESCRIPTIONS = [
    "Define the area of interest, output folder, timezone, and parallel processing first, then "
    "choose the data in the other tabs. The elevation raster is optional.",
    "Gridded weather from NOAA AORC, PRISM, gridMET, ERA5-Land, CHIRPS 3.0, or TAMSAT: daily and hourly series, "
    "FAO-56 reference ET, and SWAT+ files.",
    "Observed data. United States: USGS water quantity and quality, EPA Water Quality Portal samples, "
    "and NOAA GHCN rain gauges. Brazil: ANA daily discharge, water level, and rainfall.",
    "Remote sensing evapotranspiration: monthly OpenET and MODIS means over the area of interest "
    "or over each of its polygons.",
]
DEFAULT_TIMEZONE = "Etc/GMT+6"
PARALLEL_KEY = "weather_extractor/parallel_workers"
# Files of each Run, to ask before replacing them: the subfolder of tabs 3 and 4, and what the
# gridded tab writes in the output folder itself (plus its dataset-specific files).
TAB_OUTPUT_FOLDERS = {"usgs": "usgs_water_data", "hidroweb": "hidroweb_data", "et": "evapotranspiration"}
GRIDDED_OUTPUTS = ("station_locations.csv", "weather_statistics.csv", "swatplus_weather")
DATASET_KEY = "weather_extractor/gridded_dataset"
GRID_PREVIEW_HINT = "Press 'Check available data' to see the stations on the map."
# Variables only ERA5-Land has; their boxes are hidden for the other datasets.
ERA5_ONLY = ("evap", "runoff", "soil")
ALL_VARIABLES = ("pcp", "tmp", "slr", "hmd", "wnd", "eto")
# Gridded datasets of tab 2: combo label and tooltip, first year, name, cell size, the smallest
# custom grid (km), its variables, and whether it has hourly values.
GRIDDED_DATASETS = {
    "aorc": {
        "label": "AORC (USA, ~800 m, from 1979)", "first_year": 1979, "first_tip": "From 1979 (data starts on 1979-02-01)",
        "name": "AORC", "cell": "~800 m", "min_block": 1.0, "variables": ALL_VARIABLES, "hourly": True,
    },
    "prism": {
        "label": "PRISM (USA, ~4.6 km, from 1981)",
        "tip": "Daily precipitation and Tmin/Tmax from Earth Engine; uses the configured project.",
        "first_year": 1981, "first_tip": "From 1981", "name": "PRISM", "cell": "~4.6 km",
        "min_block": 5.0, "variables": ("pcp", "tmp"), "hourly": False,
    },
    "gridmet": {
        "label": "gridMET (USA, ~4.6 km, from 1979)",
        "tip": "Daily gridded meteorology from Earth Engine; select the standard weather fields and wind direction.",
        "first_year": 1979, "first_tip": "From 1979", "name": "gridMET", "cell": "~4.6 km",
        "min_block": 5.0, "variables": ("pcp", "tmp", "slr", "wnd", "rmin", "rmax", "sph", "th"),
        "hourly": False,
    },
    "era5land": {
        "label": "ERA5-Land (World, ~9 km, from 1950)", "first_year": 1950, "first_tip": "From 1950",
        "name": "ERA5-Land", "cell": "~9 km", "min_block": 10.0, "variables": ALL_VARIABLES + ERA5_ONLY,
        "hourly": True,
    },
    "chirps_rnl": {
        "label": "CHIRPS 3.0 RNL (World, ~5.5 km, from 1981)", "tip": "Daily rain, with reanalyses from ERA5. Ideal for long-term historical research",
        "first_year": 1981, "first_tip": "From 1981", "name": "CHIRPS 3.0 RNL", "cell": "~5.5 km",
        "min_block": 6.0, "variables": ("pcp",), "hourly": False,
    },
    "chirps_sat": {
        "label": "CHIRPS 3.0 SAT (World, ~5.5 km, from 1981)", "tip": "Daily rain, with satellite downscaling; It captures short, intense convective storms better than reanalysis",
        "first_year": 1981, "first_tip": "From 1981", "name": "CHIRPS 3.0 SAT", "cell": "~5.5 km",
        "min_block": 6.0, "variables": ("pcp",), "hourly": False,
    },
    "tamsat": {
        "label": "TAMSAT (Africa, ~4 km, from 1983)",
        "tip": "Daily rainfall from public TAMSAT v3.1 NetCDF files; one file is read per day.",
        "first_year": 1983, "first_tip": "From 1983", "name": "TAMSAT", "cell": "~4 km",
        "min_block": 4.0, "variables": ("pcp",), "hourly": False,
    },
    "arc2": {
        "label": "ARC2 (Africa, ~11 km, from 1983)",
        "tip": "Daily precipitation from NOAA CPC's public ARC2 binary archive; one full-domain file per day.",
        "first_year": 1983, "first_tip": "From 1983", "name": "ARC2", "cell": "~11 km",
        "min_block": 10.0, "variables": ("pcp",), "hourly": False,
    },
    "rfe2": {
        "label": "RFE2 (Africa, ~11 km, from 2001)",
        "tip": "Daily precipitation from NOAA CPC's public RFE2 binary archive; one full-domain file per day.",
        "first_year": 2001, "first_tip": "From 2001", "name": "RFE2", "cell": "~11 km",
        "min_block": 10.0, "variables": ("pcp",), "hourly": False,
    },
}
# Read through Google Earth Engine, with the setup of tab 4.
EARTH_ENGINE_DATASETS = ("era5land", "chirps_rnl", "chirps_sat", "gridmet", "prism")
GRIDMET_VARIABLE_PRESENTATION = {
    "pcp": ("Precipitation (pr)", "Daily precipitation total (mm)"),
    "tmp": ("Tmin + Tmax (tmmn/tmmx)", "Daily minimum and maximum temperature (°C)"),
    "slr": ("Solar radiation (srad)", "Daily mean downward shortwave radiation (MJ/m²/day)"),
    "wnd": ("Wind speed (vs)", "Daily wind speed at 10 m (m/s)"),
    "rmin": ("Minimum RH (rmin)", "Daily minimum relative humidity (%)"),
    "rmax": ("Maximum RH (rmax)", "Daily maximum relative humidity (%)"),
    "sph": ("Specific humidity (sph)", "Daily specific humidity (kg/kg)"),
    "th": ("Wind direction (th)", "Daily wind direction (degrees clockwise from north)"),
}
# Without any progress for this long, the progress line says the server is not answering.
STALL_SECONDS = 300
SERVER_NAMES = {
    "aorc": "The AORC archive (AWS)",
    "era5land": "Google Earth Engine",
    "gridmet": "Google Earth Engine",
    "chirps_rnl": "Google Earth Engine",
    "chirps_sat": "Google Earth Engine",
    "prism": "Google Earth Engine",
    "tamsat": "The TAMSAT public NetCDF archive",
    "arc2": "The NOAA CPC ARC2 public archive",
    "rfe2": "The NOAA CPC RFE2 public archive",
    "usgs": "The USGS, EPA, or NOAA service",
    "hidroweb": "The HidroWeb portal (ANA)",
    "et": "Google Earth Engine",
}
US_STANDARD_TIMES = {
    -5: "US Eastern Standard Time (GMT-5)",
    -6: "US Central Standard Time (GMT-6)",
    -7: "US Mountain Standard Time (GMT-7)",
    -8: "US Pacific Standard Time (GMT-8)",
}


def _timezone_choices():
    """Fixed UTC offsets only: local standard time, never daylight saving time.

    IANA "Etc/GMT+6" means UTC-06:00, so the sign is reversed for display.
    """
    choices = [(f"Etc/GMT{-hours:+d}", label) for hours, label in US_STANDARD_TIMES.items()]
    choices.append(("UTC", "UTC (GMT+0)"))
    for hours in range(-12, 15):
        if hours != 0 and hours not in US_STANDARD_TIMES:
            choices.append((f"Etc/GMT{-hours:+d}", f"GMT{hours:+d}"))
    return choices


def _format_duration(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {seconds:02d} s"
    return f"{seconds} s"


def plugin_version():
    """The version in metadata.txt, for the window title."""
    from .about import version

    return version()


def crs_definition(crs):
    """Return a CRS string that both QGIS and GDAL understand."""
    authid = crs.authid()
    if authid.upper().startswith("EPSG:"):
        return authid
    return crs.toWkt(Qgis.CrsWktVariant.PreferredGdal)


class WeatherExtractorDialog(QDialog):
    extractionRequested = pyqtSignal(object)
    gridPreviewRequested = pyqtSignal(object)
    gridPreviewInvalidated = pyqtSignal()
    usgsCheckRequested = pyqtSignal(object)
    hidrowebCheckRequested = pyqtSignal(object)
    etCheckRequested = pyqtSignal(object)
    cancelRequested = pyqtSignal()

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.setWindowTitle(f"Weather Extractor {plugin_version()}".strip())
        self.setMinimumWidth(540)

        layout = QVBoxLayout(self)

        aoi_group = QGroupBox("Area of interest (required)")
        aoi_form = QFormLayout(aoi_group)

        self.aoi_source = QComboBox()
        self.aoi_source.addItem("Load a polygon file from disk", "shapefile")
        self.aoi_source.addItem("Load a point of interest", "points_file")
        self.aoi_source.addItem("Choose a polygon layer from the project", "selected_layer")
        self.aoi_source.addItem("Draw a polygon on the map", "draw")
        self.aoi_source.addItem("Enter bounding coordinates", "bounds")
        self.aoi_source.setToolTip("The area of interest, or points of interest (gridded data only)")

        self.layer_combo = QComboBox()
        self._refresh_layer_combo()
        self.layer_combo.setToolTip(
            "It can be a mask layer that defines the area of interest"
        )
        # Layers added to or removed from the project while the window is open.
        project = QgsProject.instance()
        project.layersAdded.connect(self._refresh_layer_combo)
        project.layersRemoved.connect(self._refresh_layer_combo)
        self.finished.connect(self._stop_following_layers)
        self.layer_combo.destroyed.connect(self._stop_following_layers)

        self.shapefile_edit = QLineEdit()
        self.shapefile_edit.setPlaceholderText("Select a polygon file (.shp, .gpkg, .geojson)")
        self.shapefile_button = QPushButton("Browse...")
        self.shapefile_button.clicked.connect(self._browse_shapefile)
        self._set_tooltip(
            "Polygon file (shapefile, GeoPackage, or GeoJSON)",
            self.shapefile_edit,
            self.shapefile_button,
        )
        self.points_edit = QLineEdit()
        self.points_edit.setPlaceholderText("Select a point file (.shp, .gpkg, .geojson)")
        self.points_button = QPushButton("Browse...")
        self.points_button.clicked.connect(self._browse_points)
        self._set_tooltip(
            "Point file: one gridded station per point",
            self.points_edit,
            self.points_button,
        )

        self.draw_button = QPushButton("Draw polygon on map...")
        self.draw_button.clicked.connect(self._start_drawing)
        self.draw_button.setToolTip(
            "Click to add vertex; Right-click or press Enter to finish; "
            "Backspace removes the last vertex; Esc cancels."
        )

        self.bounds_widget = QWidget()
        bounds_grid = QGridLayout(self.bounds_widget)
        bounds_grid.setContentsMargins(0, 0, 0, 0)
        self.west_lon = self._coordinate_input()
        self.south_lat = self._coordinate_input()
        self.east_lon = self._coordinate_input()
        self.north_lat = self._coordinate_input()
        bounds_grid.addWidget(QLabel("West"), 0, 0)
        bounds_grid.addWidget(self.west_lon, 0, 1)
        bounds_grid.addWidget(QLabel("South"), 0, 2)
        bounds_grid.addWidget(self.south_lat, 0, 3)
        bounds_grid.addWidget(QLabel("East"), 1, 0)
        bounds_grid.addWidget(self.east_lon, 1, 1)
        bounds_grid.addWidget(QLabel("North"), 1, 2)
        bounds_grid.addWidget(self.north_lat, 1, 3)
        self._set_tooltip(
            "Box edges, in the units of the selected CRS",
            self.west_lon,
            self.south_lat,
            self.east_lon,
            self.north_lat,
        )
        self.bounds_crs = QgsProjectionSelectionWidget()
        self.bounds_crs.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        self.bounds_crs.setToolTip("CRS of the box coordinates")
        self.bounds_crs.crsChanged.connect(self._update_bounds_ranges)
        bounds_grid.addWidget(QLabel("CRS"), 2, 0)
        bounds_grid.addWidget(self.bounds_crs, 2, 1, 1, 3)
        self._update_bounds_ranges()
        self._draw_tool = None
        self._loaded_file = None

        # One form row whose label and field follow the selected input type.
        self.source_pages = {
            "shapefile": (
                "Vector file (required)",
                self._row_widget(self.shapefile_edit, self.shapefile_button),
            ),
            "points_file": (
                "Vector file (required)",
                self._row_widget(self.points_edit, self.points_button),
            ),
            "selected_layer": ("Polygon layer (required)", self.layer_combo),
            "draw": ("Map drawing", self.draw_button),
            "bounds": ("Bounding coordinates", self.bounds_widget),
        }
        self.source_label = QLabel()
        self.source_stack = QStackedWidget()
        for _, widget in self.source_pages.values():
            self.source_stack.addWidget(widget)

        self.subbasin_filter = QCheckBox("Use only polygons selected on the map")
        self.subbasin_filter.setToolTip("Only the polygons selected on the map form the area")
        # Shown only while the box is checked, so tab 1 keeps its height.
        self.subbasin_status = QLabel()
        self.subbasin_status.setWordWrap(True)
        subbasin_widget = QWidget()
        subbasin_layout = QVBoxLayout(subbasin_widget)
        subbasin_layout.setContentsMargins(0, 0, 0, 0)
        subbasin_layout.addWidget(self.subbasin_filter)
        subbasin_layout.addWidget(self.subbasin_status)

        self.dem_path = QLineEdit()
        self.dem_path.setPlaceholderText("Optional: raster used to sample station elevation")
        self.dem_button = QPushButton("Browse...")
        self.dem_button.clicked.connect(self._browse_dem)
        self._set_tooltip(
            "Optional DEM for station elevation (-99 if empty)",
            self.dem_path,
            self.dem_button,
        )

        aoi_form.addRow("Input layer", self.aoi_source)
        aoi_form.addRow(self.source_label, self.source_stack)
        aoi_form.addRow("Multiple polygons", subbasin_widget)
        aoi_form.addRow(
            "Elevation raster (optional)", self._row_widget(self.dem_path, self.dem_button)
        )

        period_group = QGroupBox("Period, time step, and grid")
        period_form = QFormLayout(period_group)

        self.dataset = QComboBox()
        for key, dataset in GRIDDED_DATASETS.items():
            self.dataset.addItem(dataset["label"], key)
            if "tip" in dataset:
                self.dataset.setItemData(self.dataset.count() - 1, dataset["tip"], Qt.ItemDataRole.ToolTipRole)
        saved = self.dataset.findData(QgsSettings().value(DATASET_KEY, "aorc"))
        self.dataset.setCurrentIndex(max(0, saved))
        self.dataset.setToolTip(
            "ERA5-Land, CHIRPS, gridMET, and PRISM use Google Earth Engine; AORC, TAMSAT, ARC2, "
            "and RFE2 use direct public data."
        )

        latest_complete_year = max(1979, date.today().year - 1)
        self.start_year = QSpinBox()
        self.start_year.setRange(1979, latest_complete_year)
        self.start_year.setValue(max(1979, latest_complete_year - 1))
        self.end_year = QSpinBox()
        self.end_year.setRange(1979, latest_complete_year)
        self.end_year.setValue(latest_complete_year)
        self.start_year.setToolTip("From 1979 (data starts on 1979-02-01)")
        self.end_year.setToolTip(
            "Up to the latest complete year"
        )

        # CSV time steps; both can be written in one run (same hourly values).
        self.daily_step = QCheckBox("Daily")
        self.daily_step.setChecked(True)
        self.daily_step.setToolTip("Summarized per local day")
        self.hourly_step = QCheckBox("Hourly")
        self.hourly_step.setToolTip("Original hourly values")
        self.timestep_widget = self._row_widget(self.daily_step, self.hourly_step)
        self.timestep_widget.layout().addStretch(1)

        self.timezone = QComboBox()
        for value, label in _timezone_choices():
            self.timezone.addItem(label, value)
        self.timezone.setCurrentIndex(self.timezone.findData(DEFAULT_TIMEZONE))
        self.timezone.setToolTip(
            "Local standard time of the gridded and NOAA hourly data (no daylight saving time)"
        )

        # Filled by _update_dataset_widgets: the choices name the cells of the selected dataset.
        self.grid_mode = QComboBox()
        self.block_km = QDoubleSpinBox()
        self.block_km.setRange(1.0, 500.0)
        self.block_km.setDecimals(1)
        self.block_km.setValue(25.0)
        self.block_km.setSuffix(" km")
        self.block_km.setToolTip("Custom grid size (km)")
        self.grid_widget = self._row_widget(self.grid_mode, self.block_km)

        # Shared by every tab: AORC years computed at once and web requests sent at once.
        self.parallel_workers = QSpinBox()
        self.parallel_workers.setRange(1, max(1, os.cpu_count() or 1))
        self.parallel_workers.setValue(
            min(QgsSettings().value(PARALLEL_KEY, 4, type=int), self.parallel_workers.maximum())
        )
        self.parallel_workers.valueChanged.connect(lambda value: QgsSettings().setValue(PARALLEL_KEY, value))
        self.parallel_workers.setToolTip(
            "Tasks run at once in every tab: AORC years and web requests. Direct datasets use at most "
            "4 requests; Earth Engine uses the selected count. AORC uses more memory."
        )

        period_form.addRow("Dataset", self.dataset)
        period_form.addRow("First year", self.start_year)
        period_form.addRow("Last year", self.end_year)
        period_form.addRow("Time step", self.timestep_widget)
        period_form.addRow("Grid size", self.grid_widget)

        output_group = QGroupBox("Output and processing")
        output_form = QFormLayout(output_group)
        aorc_output_group = QGroupBox("Variables and export formats")
        aorc_output_form = QFormLayout(aorc_output_group)

        self.output_dir = QLineEdit()
        self.output_dir.setPlaceholderText("Choose where results will be saved")
        self.output_button = QPushButton("Browse...")
        self.output_button.clicked.connect(self._browse_output)
        self._set_tooltip(
            "Where results are saved (existing files are overwritten)",
            self.output_dir,
            self.output_button,
        )

        self.target_crs = QgsProjectionSelectionWidget()
        self.target_crs.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        self.target_crs.setToolTip(
            "CRS of the output station layers"
        )

        self.variable_checks = {}
        self.variable_labels = {}
        variables_widget = QWidget()
        variables_grid = QGridLayout(variables_widget)
        variables_grid.setContentsMargins(0, 0, 0, 0)
        for index, (key, label, tooltip) in enumerate(
            [
                ("pcp", "Precipitation", "mm; hourly values or daily sums"),
                ("tmp", "Temperature", "°C at 2 m; hourly values or daily maximum and minimum"),
                ("slr", "Solar radiation", "MJ/m²; hourly or daily sums"),
                (
                    "hmd",
                    "Humidity",
                    "Relative humidity (0 to 1); hourly values or daily means",
                ),
                (
                    "wnd",
                    "Wind",
                    "m/s at 10 m; hourly values or daily means",
                ),
                ("eto", "Reference ET", "FAO-56 Penman-Monteith grass reference ET (mm)"),
                ("evap", "Evaporation", "Total evaporation, with transpiration (mm); CSV only"),
                ("runoff", "Runoff", "Surface and subsurface runoff (mm); CSV only"),
                ("soil", "Soil moisture", "Water fraction of 4 layers (0-7, 7-28, 28-100, 100-289 cm); CSV only"),
                ("rmin", "Minimum relative humidity", "Daily minimum relative humidity (%)"),
                ("rmax", "Maximum relative humidity", "Daily maximum relative humidity (%)"),
                ("sph", "Specific humidity", "Daily specific humidity (kg/kg)"),
                ("th", "Wind direction", "Daily wind direction (degrees clockwise from north)"),
            ]
        ):
            check = QCheckBox(label)
            check.setChecked(key not in ("eto",) + ERA5_ONLY)
            check.setToolTip(tooltip)
            self.variable_checks[key] = check
            self.variable_labels[key] = (label, tooltip)
            variables_grid.addWidget(check, index // 3, index % 3)
        variables_label = QLabel("Climate variables")
        variables_label.setToolTip(
            "Fewer variables, faster download"
        )

        self.write_csv = QCheckBox("CSV files")
        self.write_csv.setChecked(True)
        self.write_csv.setToolTip(
            "One table per station"
        )
        self.write_swat = QCheckBox("SWAT+ climate files")
        self.write_swat.setChecked(False)
        self.write_swat.setToolTip(
            "Optional, for SWAT+ users: .pcp, .tmp, .slr, .hmd, .wnd and .cli files"
        )
        self.swat_pcp_step = QComboBox()
        self.swat_pcp_step.addItem("Daily", "daily")
        self.swat_pcp_step.addItem("Hourly", "hourly")
        self.swat_pcp_step.setToolTip("Time step of the .pcp files (hourly: tstep 24); the others stay daily")
        self.write_csv.toggled.connect(self.timestep_widget.setEnabled)
        self.write_swat.toggled.connect(self._update_swat_step)
        self.swat_pcp_step.setEnabled(False)

        output_form.addRow(
            "Output folder (required)", self._row_widget(self.output_dir, self.output_button)
        )
        output_form.addRow("Target CRS", self.target_crs)
        output_form.addRow("Timezone", self.timezone)
        output_form.addRow("Parallel processing", self.parallel_workers)
        aorc_output_form.addRow(variables_label, variables_widget)
        aorc_output_form.addRow(
            "Export formats", self._row_widget(self.write_csv, self.write_swat)
        )
        aorc_output_form.addRow("SWAT+ precipitation", self.swat_pcp_step)

        self.usgs_tab = UsgsTab()
        self.usgs_tab.checkRequested.connect(lambda: self._check_clicked("usgs"))
        self.usgs_tab.selectionChanged.connect(self._update_run_buttons)
        self.usgs_tab.run_button.clicked.connect(lambda: self._run_clicked("usgs"))
        self.hidroweb_tab = HidrowebTab()
        self.hidroweb_tab.checkRequested.connect(lambda: self._check_clicked("hidroweb"))
        self.hidroweb_tab.selectionChanged.connect(self._update_run_buttons)
        self.hidroweb_tab.run_button.clicked.connect(lambda: self._run_clicked("hidroweb"))
        # Observed-data sources: kind -> (widget, tab index, check signal).
        self.observed_tabs = {
            "usgs": (self.usgs_tab, TAB_OBSERVED, self.usgsCheckRequested),
            "hidroweb": (self.hidroweb_tab, TAB_OBSERVED, self.hidrowebCheckRequested),
        }

        # Each data tab has its own Run button; it turns into Cancel while that tab runs.
        # Below the options, as 'Check available data' in tab 3: the stations on the map, no download.
        self.grid_preview_button = QPushButton("Check available data")
        self.grid_preview_button.setToolTip("Show the stations on the map, without downloading data")
        self.grid_preview_button.clicked.connect(self._preview_clicked)
        self.grid_preview_status = QLabel(GRID_PREVIEW_HINT)
        self.grid_preview_status.setWordWrap(True)
        # As in tab 3: Run downloads only the preview stations selected on the map.
        self.grid_only_selected = QCheckBox("Only stations selected on the map")
        self.grid_only_selected.setToolTip("Run downloads only the preview stations selected on the map")
        self.grid_only_selected.toggled.connect(self._update_grid_counter)
        self.grid_counter = QLabel()
        self.aorc_run = QPushButton("Run")
        self.aorc_run.setToolTip("Extract gridded weather for the area of tab 1")
        self.aorc_run.clicked.connect(lambda: self._run_clicked("aorc"))
        grid_footer = QWidget()
        grid_footer_row = QHBoxLayout(grid_footer)
        grid_footer_row.setContentsMargins(0, 0, 0, 0)
        grid_footer_row.addWidget(self.grid_counter, 1)
        grid_footer_row.addWidget(self.aorc_run)
        self.et_tab = EtTab()
        self.et_tab.run_button.clicked.connect(lambda: self._run_clicked("et"))
        self.et_tab.checkRequested.connect(self._et_check_clicked)
        self.run_buttons = {
            "aorc": self.aorc_run,
            "usgs": self.usgs_tab.run_button,
            "hidroweb": self.hidroweb_tab.run_button,
            "et": self.et_tab.run_button,
        }

        # Tab 1 is shared by every data source; the other tabs hold source options.
        self.tabs = QTabWidget()
        self.tabs.addTab(self._tab_page(aoi_group, output_group), TAB_TITLES[TAB_AREA])
        self.tabs.addTab(
            self._tab_page(
                period_group, aorc_output_group, self.grid_preview_button, self.grid_preview_status,
                self.grid_only_selected, footer=grid_footer,
            ),
            TAB_TITLES[TAB_GRIDDED],
        )
        self.tabs.addTab(self._observed_page(), TAB_TITLES[TAB_OBSERVED])
        self.tabs.addTab(self.et_tab, TAB_TITLES[TAB_ET])
        # Widen the window rather than hide or clip tab titles, or the columns of the tab 3 tables.
        self.tabs.setUsesScrollButtons(False)
        bar = self.tabs.tabBar()
        titles = sum(bar.tabSizeHint(i).width() for i in range(bar.count()))
        margins = layout.contentsMargins()
        self.setMinimumWidth(max(640, titles + margins.left() + margins.right() + 4))
        for index, description in enumerate(TAB_DESCRIPTIONS):
            self.tabs.setTabToolTip(index, description)

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.buttons.rejected.connect(self.reject)

        self.progress_label = QLabel("Ready to extract.")
        self.progress_label.setWordWrap(True)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)

        # Lists open below their field; some styles open them over it, upwards.
        for combo in self.tabs.findChildren(QComboBox):
            combo.setStyleSheet("combobox-popup: 0;")
        self.dataset.setMaxVisibleItems(15)
        layout.addWidget(self.tabs)
        layout.addWidget(self.progress_label)
        layout.addWidget(self.progress_bar)
        layout.addWidget(self.buttons)
        self._input_groups = (aoi_group, output_group, period_group, aorc_output_group, self.grid_only_selected)
        # Refreshes the elapsed time every second, also while a server is slow to answer.
        self._progress = (0.0, "")
        self._progress_time = time.monotonic()
        self._clock = QTimer(self)
        self._clock.setInterval(1000)
        self._clock.timeout.connect(lambda: self._show_progress(*self._progress))
        self._running = False
        self._running_kind = None
        self._previewing = False
        self._grid_preview_layer_id = None
        self._subbasin_layer = None
        self._started = time.monotonic()
        self.aoi_source.currentIndexChanged.connect(self._update_source_widgets)
        self.aoi_source.currentIndexChanged.connect(self._update_subbasin_layer)
        self.layer_combo.currentIndexChanged.connect(self._update_subbasin_layer)
        self.shapefile_edit.textChanged.connect(self._update_subbasin_layer)
        self.subbasin_filter.toggled.connect(self._subbasin_filter_changed)
        self.grid_mode.currentIndexChanged.connect(self._update_grid_widgets)
        self.dataset.currentIndexChanged.connect(self._update_dataset_widgets)
        # A new area makes the last availability checks obsolete.
        for tab in (self.usgs_tab, self.hidroweb_tab, self.et_tab):
            self.aoi_source.currentIndexChanged.connect(tab.invalidate)
            self.layer_combo.currentIndexChanged.connect(tab.invalidate)
            self.shapefile_edit.textChanged.connect(tab.invalidate)
            self.bounds_crs.crsChanged.connect(tab.invalidate)
            for field in (self.west_lon, self.south_lat, self.east_lon, self.north_lat):
                field.valueChanged.connect(tab.invalidate)
        # Only what moves the stations clears the preview; years and variables do not, so the
        # stations selected on the map stay selected.
        for signal in (
            self.aoi_source.currentIndexChanged,
            self.layer_combo.currentIndexChanged,
            self.shapefile_edit.textChanged,
            self.points_edit.textChanged,
            self.bounds_crs.crsChanged,
            self.west_lon.valueChanged,
            self.south_lat.valueChanged,
            self.east_lon.valueChanged,
            self.north_lat.valueChanged,
            self.dataset.currentIndexChanged,
            self.grid_mode.currentIndexChanged,
            self.block_km.valueChanged,
        ):
            signal.connect(self._invalidate_grid_preview)
        self._update_source_widgets()
        self._update_subbasin_layer()
        self._update_dataset_widgets()
        self._update_run_buttons()

    def _observed_page(self):
        """Tab 3: the source selector, and below it the options of the chosen source."""
        self.observed_source = QComboBox()
        self.observed_source.setToolTip("Country and agencies of the observed data")
        self.observed_stack = QStackedWidget()
        for kind, label in OBSERVED_SOURCES.items():
            self.observed_source.addItem(label, kind)
            widget = self.observed_tabs[kind][0]
            widget.layout().setContentsMargins(0, 0, 0, 0)
            self.observed_stack.addWidget(widget)
        saved = self.observed_source.findData(QgsSettings().value(OBSERVED_KEY, "usgs"))
        self.observed_source.setCurrentIndex(max(0, saved))
        self.observed_stack.setCurrentIndex(self.observed_source.currentIndex())
        self.observed_source.currentIndexChanged.connect(self._observed_source_changed)
        page = QWidget()
        column = QVBoxLayout(page)
        source_form = QFormLayout()
        source_label = QLabel("Source")
        # The width of the longest label below, so the fields line up.
        source_label.setMinimumWidth(QLabel("Search margin").sizeHint().width())
        source_form.addRow(source_label, self.observed_source)
        column.addLayout(source_form)
        column.addWidget(self.observed_stack, 1)
        return page

    def _observed_source_changed(self, index):
        self.observed_stack.setCurrentIndex(index)
        QgsSettings().setValue(OBSERVED_KEY, self.observed_source.currentData())

    @staticmethod
    def _tab_page(*widgets, footer=None):
        page = QWidget()
        column = QVBoxLayout(page)
        for widget in widgets:
            column.addWidget(widget)
        column.addStretch(1)
        if footer is not None:
            column.addWidget(footer)
        return page

    @staticmethod
    def _set_tooltip(text, *widgets):
        for widget in widgets:
            widget.setToolTip(text)

    @staticmethod
    def _row_widget(*widgets):
        container = QWidget()
        row = QHBoxLayout(container)
        row.setContentsMargins(0, 0, 0, 0)
        for widget in widgets:
            row.addWidget(widget)
        return container

    def _update_run_buttons(self):
        idle = (
            not self._running
            and not self._previewing
            and not self.et_tab._checking
            and not any(tab._checking for tab, _, _ in self.observed_tabs.values())
        )
        ready = {"aorc": idle, "et": idle}
        for kind, (tab, _, _) in self.observed_tabs.items():
            ready[kind] = idle and tab.can_run()
        for kind, button in self.run_buttons.items():
            running_here = self._running_kind == kind
            button.setText("Cancel" if running_here else "Run")
            button.setEnabled(running_here or ready[kind])
        # The Cancel button of a check or download is in the page of its source.
        self.observed_source.setEnabled(
            not self._running and not self._previewing
            and not any(tab._checking for tab, _, _ in self.observed_tabs.values())
        )
        self.grid_preview_button.setText("Cancel check" if self._previewing else "Check available data")
        self.grid_preview_button.setEnabled(self._previewing or idle)

    def _invalidate_grid_preview(self, *_):
        """The stations move: the preview layer and its map selection no longer apply."""
        if self._grid_preview_layer_id is not None:
            self.grid_preview_status.setText("Settings changed. Check available data again to refresh the map.")
        self.grid_preview_status.setToolTip("")
        self.set_grid_preview_layer(None)
        self.gridPreviewInvalidated.emit()

    def _preview_clicked(self):
        if self._previewing:
            self.cancelRequested.emit()
            self.grid_preview_status.setText("Canceling check...")
            return
        if not self.validate_area(require_output=False):
            return
        settings = self.get_settings()
        if settings["start_year"] > settings["end_year"]:
            self._invalid(TAB_GRIDDED, "Invalid year range", "The first year must be on or before the last year.")
            return
        if not settings["variables"]:
            self._invalid(TAB_GRIDDED, "No climate variables", "Select at least one variable.")
            return
        if settings["dataset"] in EARTH_ENGINE_DATASETS and not self.et_tab.confirm_setup(
            f"{GRIDDED_DATASETS[settings['dataset']]['name']} data", action="Check available data"
        ):
            return
        self.gridPreviewRequested.emit(settings)

    def set_grid_previewing(self, previewing):
        self._previewing = previewing
        for group in self._input_groups:
            group.setEnabled(not previewing and not self._running)
        self.usgs_tab.set_running(previewing or self._running)
        self.hidroweb_tab.set_running(previewing or self._running)
        self.et_tab.set_running(previewing or self._running)
        self._update_run_buttons()
        if previewing:
            self.grid_preview_status.setText("Building the station map and checking dataset coverage metadata...")

    def _check_clicked(self, kind):
        tab, index, signal = self.observed_tabs[kind]
        if tab._checking:
            self.cancelRequested.emit()
            return
        if not self.validate_area():
            return
        settings = self.get_settings()
        if settings[kind]["start_date"] > settings[kind]["end_date"]:
            self._invalid(index, "Invalid period", "The start date must be on or before the end date.")
            return
        signal.emit(settings)

    def _run_clicked(self, kind):
        if self._running:
            if self._running_kind == kind:
                self.cancelRequested.emit()
                self.progress_label.setText(
                    "Cancellation requested. Waiting for the active download to stop..."
                )
            return
        if kind in self.observed_tabs:
            valid = self.validate_area() and self.validate_observed(kind) and self.observed_tabs[kind][0].confirm_run()
        elif kind == "et":
            valid = self.validate_area() and self.validate_et()
        else:
            valid = self.validate()
        if not valid or not self._confirm_replace(kind):
            return
        self.set_running(True, kind)
        self.extractionRequested.emit(dict(self.get_settings(), kind=kind))

    def _confirm_replace(self, kind):
        """Before a run that would overwrite the files of an earlier one, ask."""
        folder = Path(self.output_dir.text().strip())
        if not folder.is_dir():
            return True
        if kind in TAB_OUTPUT_FOLDERS:
            target = folder / TAB_OUTPUT_FOLDERS[kind]
            existing = target.is_dir() and any(target.iterdir())
        else:
            existing = any((folder / name).exists() for name in GRIDDED_OUTPUTS) or any(
                next(folder.glob(pattern), None) is not None
                for pattern in (
                    "aorc_*", "era5_*", "chirps_*", "gridmet_*", "prism_*", "tamsat_*", "arc2_*", "rfe2_*"
                )
            )
        if not existing:
            return True
        answer = QMessageBox.question(
            self, "Files already exist", "Replace the files in the destination?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def set_running(self, running, kind=None):
        self._running = running
        self._running_kind = kind if running else None
        for group in self._input_groups:
            group.setEnabled(not running)
        self.usgs_tab.set_running(running)
        self.hidroweb_tab.set_running(running)
        self.et_tab.set_running(running)
        self._update_run_buttons()
        if running:
            self._started = time.monotonic()
            self.progress_bar.setValue(0)
            self._progress = (0.0, "Preparing extraction...")
            self._progress_time = self._started
            self.progress_label.setText("Preparing extraction...")
            self._clock.start()
        else:
            self._clock.stop()

    def set_checking(self, checking, kind="usgs"):
        """Availability check of an observed-data tab running in the background."""
        self.observed_tabs[kind][0].set_checking(checking)
        for group in self._input_groups[:2]:
            group.setEnabled(not checking)
        self._update_run_buttons()

    def _et_check_clicked(self):
        """Tab 4: which polygons have ET data in the period, before downloading."""
        if self.et_tab._checking:
            self.cancelRequested.emit()
            return
        if not self.validate_area(require_output=False):
            return
        settings = self.et_tab.get_settings()
        if settings["start_year"] > settings["end_year"]:
            self._invalid(TAB_ET, "Invalid year range", "The first year must be on or before the last year.")
            return
        if not settings["products"]:
            self._invalid(TAB_ET, "No product selected", "Check OpenET, MODIS, or both.")
            return
        if not self.et_tab.confirm_setup(action="Check available data"):
            return
        self.etCheckRequested.emit(self.get_settings())

    def set_et_checking(self, checking):
        """The tab 4 check running in the background."""
        self.et_tab.set_checking(checking)
        for group in self._input_groups[:2]:
            group.setEnabled(not checking)
        self._update_run_buttons()

    def set_progress(self, percentage, message):
        self._progress = (percentage, message)
        self._progress_time = time.monotonic()
        self._show_progress(percentage, message)

    def _show_progress(self, percentage, message):
        self.progress_bar.setValue(max(0, min(100, round(percentage))))
        if self._running:
            elapsed = time.monotonic() - self._started
            message += f" | Elapsed {_format_duration(elapsed)}"
            # Early estimates are unreliable, so wait for a few percent.
            if 3 <= percentage < 100:
                remaining = elapsed * (100 - percentage) / percentage
                message += f", about {_format_duration(remaining)} left"
        stalled = self._running and time.monotonic() - self._progress_time >= STALL_SECONDS
        if stalled:
            server = self._running_kind
            if server == "aorc":
                server = self.dataset.currentData()
            message += (
                f"\n{SERVER_NAMES.get(server, 'The server')} has not answered for "
                f"{_format_duration(time.monotonic() - self._progress_time)}; it may be down. Please wait."
            )
        self.progress_label.setStyleSheet("color: rgb(190, 0, 0)" if stalled else "")
        self.progress_label.setText(message)

    @staticmethod
    def _coordinate_input():
        field = QDoubleSpinBox()
        field.setSingleStep(0.1)
        field.setKeyboardTracking(False)
        return field

    def _update_bounds_ranges(self, *_):
        crs = self.bounds_crs.crs()
        geographic = not crs.isValid() or crs.isGeographic()
        for field, limit in (
            (self.west_lon, 180.0),
            (self.east_lon, 180.0),
            (self.south_lat, 90.0),
            (self.north_lat, 90.0),
        ):
            if geographic:
                field.setDecimals(6)
                field.setRange(-limit, limit)
                field.setSingleStep(0.1)
            else:
                field.setDecimals(2)
                field.setRange(-1e9, 1e9)
                field.setSingleStep(1000.0)

    def _browse_shapefile(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select AOI polygon file", "", VECTOR_FILE_FILTER
        )
        if path:
            self.shapefile_edit.setText(path)
            self._load_vector(path)

    def _browse_points(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select a point file", "", VECTOR_FILE_FILTER
        )
        if path:
            self.points_edit.setText(path)
            self._load_vector(path, points=True)

    def _load_vector(self, path, points=False):
        layer = QgsVectorLayer(path, Path(path).stem, "ogr")
        wanted = Qgis.GeometryType.Point if points else Qgis.GeometryType.Polygon
        if not layer.isValid() or layer.geometryType() != wanted:
            kind = "point" if points else "polygon"
            QMessageBox.warning(self, "Invalid file", f"QGIS could not read this {kind} file.")
            return
        if not layer.crs().isValid():
            QMessageBox.warning(self, "Missing CRS", "The file must have a defined CRS.")
            return
        QgsProject.instance().addMapLayer(layer)
        # Reuse this project layer at run time so the file is not added twice.
        self._loaded_file = (path, layer.id())
        if not points:
            self._select_polygon_layer(layer, switch_source=False)
        self.iface.setActiveLayer(layer)
        self.iface.zoomToActiveLayer()

    def _refresh_layer_combo(self, *_):
        """The polygon layers of the project, kept current; the chosen layer stays chosen."""
        if sip.isdeleted(self.layer_combo):
            self._stop_following_layers()
            return
        current = self.layer_combo.currentData()
        self.layer_combo.blockSignals(True)
        self.layer_combo.clear()
        self.layer_combo.addItem("Select a polygon layer", None)
        for layer in QgsProject.instance().mapLayers().values():
            if (
                layer.isValid()
                and layer.type() == Qgis.LayerType.Vector
                and layer.geometryType() == Qgis.GeometryType.Polygon
            ):
                self.layer_combo.addItem(layer.name(), layer.id())
        self.layer_combo.setCurrentIndex(max(0, self.layer_combo.findData(current)))
        self.layer_combo.blockSignals(False)
        # The chosen layer was removed: the area and the last checks change with it.
        if self.layer_combo.currentData() != current:
            self.layer_combo.currentIndexChanged.emit(self.layer_combo.currentIndex())

    def _stop_following_layers(self, *_):
        project = QgsProject.instance()
        for signal in (project.layersAdded, project.layersRemoved):
            try:
                signal.disconnect(self._refresh_layer_combo)
            except (TypeError, RuntimeError):
                pass

    def _select_polygon_layer(self, layer, switch_source=True):
        index = self.layer_combo.findData(layer.id())
        if index < 0:
            self.layer_combo.addItem(layer.name(), layer.id())
            index = self.layer_combo.count() - 1
        self.layer_combo.setCurrentIndex(index)
        if switch_source:
            self.aoi_source.setCurrentIndex(self.aoi_source.findData("selected_layer"))

    def _start_drawing(self):
        self.hide()
        self.iface.messageBar().pushInfo(
            "Weather Extractor",
            "Click to add each vertex of the AOI. Right-click or Enter finishes, "
            "Backspace removes the last vertex, Esc cancels.",
        )
        self._draw_tool = AOIPolygonTool(self.iface, self._drawing_finished)
        self.iface.mapCanvas().setMapTool(self._draw_tool)

    def _drawing_finished(self, layer):
        if layer is not None:
            self._select_polygon_layer(layer)
        self.show()
        self.raise_()
        self.activateWindow()

    def _browse_output(self):
        path = QFileDialog.getExistingDirectory(self, "Select output folder")
        if path:
            self.output_dir.setText(path)

    def _browse_dem(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select elevation raster", "", "Raster datasets (*.tif *.tiff *.img);;All files (*)"
        )
        if path:
            self.dem_path.setText(path)

    def _update_source_widgets(self):
        label, current = self.source_pages[self.aoi_source.currentData()]
        self.source_label.setText(label)
        for _, widget in self.source_pages.values():
            # Size the stack to the visible page only.
            policy = QSizePolicy.Policy.Preferred if widget is current else QSizePolicy.Policy.Ignored
            widget.setSizePolicy(policy, policy)
        self.source_stack.setCurrentWidget(current)
        # Let the form lay the page out again (full width, the height of this page only).
        self.source_stack.updateGeometry()
        # Points of interest have no area: only the gridded data tab works with them.
        points = self.aoi_source.currentData() == "points_file"
        for index in POLYGON_TABS:
            self.tabs.setTabEnabled(index, not points)
            note = "\nNeeds a polygon area of interest (tab 1)." if points else ""
            self.tabs.setTabToolTip(index, TAB_DESCRIPTIONS[index] + note)
        if self.grid_mode.count():
            self._update_grid_choices()

    def _selection_layer(self):
        source = self.aoi_source.currentData()
        if source == "selected_layer":
            layer_id = self.layer_combo.currentData()
            return QgsProject.instance().mapLayer(layer_id) if layer_id else None
        if source == "shapefile" and self._loaded_file is not None:
            path, layer_id = self._loaded_file
            if path == self.shapefile_edit.text().strip():
                return QgsProject.instance().mapLayer(layer_id)
        return None

    def _update_subbasin_layer(self, *_):
        layer = self._selection_layer()
        if layer is self._subbasin_layer:
            self._update_subbasin_status()
            return
        if self._subbasin_layer is not None:
            try:
                self._subbasin_layer.selectionChanged.disconnect(self._subbasin_selection_changed)
            except (TypeError, RuntimeError):
                pass
        self._subbasin_layer = layer
        selectable = (
            layer is not None
            and layer.isValid()
            and layer.geometryType() == Qgis.GeometryType.Polygon
        )
        self.subbasin_filter.setEnabled(selectable)
        if selectable:
            layer.selectionChanged.connect(self._subbasin_selection_changed)
        elif self.subbasin_filter.isChecked():
            self.subbasin_filter.blockSignals(True)
            self.subbasin_filter.setChecked(False)
            self.subbasin_filter.blockSignals(False)
        self._update_subbasin_status()

    def _update_subbasin_status(self):
        self.subbasin_status.setVisible(self.subbasin_filter.isChecked())
        if not self.subbasin_filter.isChecked():
            self.subbasin_status.setText("")
        elif self._subbasin_layer is None:
            self.subbasin_status.setText("Load a polygon layer to select its polygons.")
        else:
            try:
                count = len(self._subbasin_layer.selectedFeatureIds())
            except RuntimeError:
                self._update_subbasin_layer()
                return
            self.subbasin_status.setText(
                f"Using {count:,} selected polygon(s)." if count else "Select one or more polygons on the map."
            )

    def _subbasin_selection_changed(self, *_):
        self._update_subbasin_status()
        if self.subbasin_filter.isChecked():
            for tab in (self.usgs_tab, self.hidroweb_tab, self.et_tab):
                tab.invalidate()
            self._invalidate_grid_preview()

    def _subbasin_filter_changed(self, _checked):
        self._update_subbasin_status()
        for tab in (self.usgs_tab, self.hidroweb_tab, self.et_tab):
            tab.invalidate()
        self._invalidate_grid_preview()

    def _update_grid_widgets(self):
        # The second box, for the size of the custom grid.
        self.block_km.setVisible(self.grid_mode.currentData() == "block")

    def _update_grid_choices(self):
        """Grid size choices: the original cell size of the dataset, and the modes the tab 1 input allows."""
        dataset = GRIDDED_DATASETS[self.dataset.currentData()]
        points = self.aoi_source.currentData() == "points_file"
        current = self.grid_mode.currentData()
        self.grid_mode.blockSignals(True)
        self.grid_mode.clear()
        for mode, label in GRID_CHOICES:
            self.grid_mode.addItem(label.format(cell=dataset["cell"]), mode)
            # 'Coordinate of interest' needs a point file; the other choices need a polygon area.
            self.grid_mode.model().item(self.grid_mode.count() - 1).setEnabled((mode == "points") == points)
        modes = [mode for mode, _ in GRID_CHOICES]
        if points:
            wanted = "points"
        else:
            wanted = current if current in modes and current != "points" else "single"
        self.grid_mode.setCurrentIndex(modes.index(wanted))
        self.grid_mode.blockSignals(False)
        self.grid_mode.setToolTip("Where the stations go; Custom grid averages the cells in blocks of the size typed")
        self._update_grid_widgets()

    def _update_dataset_widgets(self):
        """Years, grid choices, and variables of the dataset chosen in tab 2."""
        key = self.dataset.currentData()
        QgsSettings().setValue(DATASET_KEY, key)
        dataset = GRIDDED_DATASETS[key]
        for field in (self.start_year, self.end_year):
            field.setMinimum(dataset["first_year"])
        self.start_year.setToolTip(dataset["first_tip"])
        self.block_km.setMinimum(dataset["min_block"])
        self._update_grid_choices()
        for variable, check in self.variable_checks.items():
            check.setVisible(variable in dataset["variables"])
            label, tooltip = self.variable_labels[variable]
            if key == "gridmet" and variable in GRIDMET_VARIABLE_PRESENTATION:
                label, tooltip = GRIDMET_VARIABLE_PRESENTATION[variable]
            check.setText(label)
            check.setToolTip(tooltip)
        # These datasets are daily only: no hourly CSV, and daily SWAT+ precipitation.
        self.hourly_step.setVisible(dataset["hourly"])
        if not dataset["hourly"]:
            self.daily_step.setChecked(True)
        self.daily_step.setEnabled(dataset["hourly"])
        self._update_swat_step()

    def _update_swat_step(self, *_):
        """'SWAT+ precipitation' can be hourly only for the datasets with hourly values."""
        hourly = GRIDDED_DATASETS[self.dataset.currentData()]["hourly"]
        if not hourly:
            self.swat_pcp_step.setCurrentIndex(self.swat_pcp_step.findData("daily"))
        self.swat_pcp_step.setEnabled(self.write_swat.isChecked() and hourly)

    # -- Stations of the preview layer (tab 2) ------------------------------------

    def set_grid_preview_layer(self, layer_id):
        """The preview layer of tab 2; 'Only stations selected on the map' reads its selection."""
        layer = self._grid_preview_layer()
        if layer is not None:
            try:
                layer.selectionChanged.disconnect(self._update_grid_counter)
            except (TypeError, RuntimeError):
                pass
        self._grid_preview_layer_id = layer_id
        layer = self._grid_preview_layer()
        if layer is not None:
            layer.selectionChanged.connect(self._update_grid_counter)
        self._update_grid_counter()

    def _grid_preview_layer(self):
        if not self._grid_preview_layer_id:
            return None
        return QgsProject.instance().mapLayer(self._grid_preview_layer_id)

    def grid_selected_stations(self):
        layer = self._grid_preview_layer()
        if layer is None:
            return []
        return sorted({feature["station"] for feature in layer.selectedFeatures()})

    def _update_grid_counter(self, *_):
        """Stations the next Run downloads, as the 'Selected' counter of tab 3."""
        layer = self._grid_preview_layer()
        if layer is None:
            self.grid_counter.setText("")
            return
        total = layer.featureCount()
        if self.grid_only_selected.isChecked():
            self.grid_counter.setText(f"Selected: {len(self.grid_selected_stations()):,} of {total:,} station(s)")
        else:
            self.grid_counter.setText(f"Selected: {total:,} station(s)")

    def get_settings(self):
        mode = self.grid_mode.currentData()
        dataset = self.dataset.currentData()
        source = self.aoi_source.currentData()
        layer_id = self.layer_combo.currentData()
        path = self.shapefile_edit.text().strip()
        selected_subbasins = None
        if self.subbasin_filter.isChecked():
            layer = self._selection_layer()
            selected_subbasins = sorted(layer.selectedFeatureIds()) if layer is not None else []
        points_path = self.points_edit.text().strip()
        loaded = (
            self._loaded_file is not None
            and QgsProject.instance().mapLayer(self._loaded_file[1]) is not None
        )
        if source == "shapefile" and loaded and self._loaded_file[0] == path:
            # The browsed file is already a project layer; use it directly.
            source, layer_id = "selected_layer", self._loaded_file[1]
        elif source == "points_file":
            # The point layer browsed in this tab, if it is still in the project.
            layer_id = self._loaded_file[1] if loaded and self._loaded_file[0] == points_path else None
        return {
            "source": source,
            "layer_id": layer_id,
            "shapefile": path,
            "points_file": points_path,
            "bounds": {
                "west": self.west_lon.value(),
                "south": self.south_lat.value(),
                "east": self.east_lon.value(),
                "north": self.north_lat.value(),
            },
            "bounds_crs": crs_definition(self.bounds_crs.crs()),
            "subbasin_feature_ids": selected_subbasins,
            "dem_path": self.dem_path.text().strip(),
            "dataset": dataset,
            "start_year": self.start_year.value(),
            "end_year": self.end_year.value(),
            "timesteps": [
                step for step, check in (("daily", self.daily_step), ("hourly", self.hourly_step))
                if check.isChecked() and (step == "daily" or GRIDDED_DATASETS[dataset]["hourly"])
            ],
            "swat_pcp_step": self.swat_pcp_step.currentData(),
            "timezone": self.timezone.currentData(),
            "grid_mode": mode,
            "block_km": self.block_km.value(),
            # Filled by the plugin for the point modes (coordinates of interest, polygon centroids).
            "points": [],
            # Only the preview stations selected on the map; None means every station.
            "station_ids": self.grid_selected_stations() if self.grid_only_selected.isChecked() else None,
            "parallel_workers": self.parallel_workers.value(),
            "output_dir": self.output_dir.text().strip(),
            "target_crs": crs_definition(self.target_crs.crs()),
            "variables": [
                key for key, check in self.variable_checks.items()
                if check.isChecked() and key in GRIDDED_DATASETS[dataset]["variables"]
            ],
            "write_csv": self.write_csv.isChecked(),
            "write_swat": self.write_swat.isChecked(),
            "usgs": self.usgs_tab.get_settings(),
            "hidroweb": self.hidroweb_tab.get_settings(),
            "et": self.et_tab.get_settings(),
        }

    def _invalid(self, tab, title, text):
        """Show the tab holding the problem, then explain it."""
        self.tabs.setCurrentIndex(tab)
        QMessageBox.warning(self, title, text)
        return False

    def validate(self):
        return self.validate_area() and self.validate_aorc()

    def validate_area(self, require_output=True):
        """Checks for tab 1, which every data source needs."""
        settings = self.get_settings()
        if settings["source"] == "selected_layer":
            if settings["layer_id"] is None:
                return self._invalid(TAB_AREA, "No layer selected", "Please choose a polygon layer in the project.")
        elif settings["source"] == "shapefile":
            if not settings["shapefile"]:
                return self._invalid(TAB_AREA, "No file selected", "Please choose a polygon file for the area of interest.")
            if not Path(settings["shapefile"]).exists():
                return self._invalid(TAB_AREA, "File not found", "The file does not exist.")
            if Path(settings["shapefile"]).suffix.lower() not in VECTOR_FILE_SUFFIXES:
                return self._invalid(TAB_AREA, "Invalid file", "Choose a shapefile, GeoPackage, or GeoJSON file.")
        elif settings["source"] == "points_file":
            if not settings["points_file"]:
                return self._invalid(TAB_AREA, "No file selected", "Please choose a point file with the points of interest.")
            if not Path(settings["points_file"]).exists():
                return self._invalid(TAB_AREA, "File not found", "The file does not exist.")
            if Path(settings["points_file"]).suffix.lower() not in VECTOR_FILE_SUFFIXES:
                return self._invalid(TAB_AREA, "Invalid file", "Choose a shapefile, GeoPackage, or GeoJSON file.")
        elif settings["source"] == "draw":
            return self._invalid(TAB_AREA, "Draw the area first", "Press 'Draw polygon on map...' and draw the area before continuing.")
        elif settings["source"] == "bounds":
            if not self.bounds_crs.crs().isValid():
                return self._invalid(TAB_AREA, "Invalid CRS", "Choose the coordinate reference system of the bounding coordinates.")
            bounds = settings["bounds"]
            if bounds["west"] >= bounds["east"] or bounds["south"] >= bounds["north"]:
                return self._invalid(TAB_AREA, "Invalid bounds", "Minimum X/Y must be less than maximum X/Y.")
        if settings["subbasin_feature_ids"] is not None:
            if not settings["subbasin_feature_ids"]:
                return self._invalid(
                    TAB_AREA,
                    "No polygons selected",
                    "Select polygons on the map, or clear 'Use only polygons selected on the map'.",
                )
        if not require_output:
            return True
        if settings["dem_path"] and not Path(settings["dem_path"]).is_file():
            return self._invalid(TAB_AREA, "Elevation raster not found", "The file does not exist.")
        if not settings["output_dir"]:
            return self._invalid(TAB_AREA, "No output folder", "Please choose an output folder.")
        output_path = Path(settings["output_dir"])
        if output_path.exists() and not output_path.is_dir():
            return self._invalid(TAB_AREA, "Invalid output folder", "This path is a file, not a folder.")
        if not output_path.exists() and not output_path.parent.is_dir():
            return self._invalid(TAB_AREA, "Invalid output folder", "The parent folder does not exist.")
        if not self.target_crs.crs().isValid():
            return self._invalid(TAB_AREA, "Invalid CRS", "Choose a target coordinate reference system.")
        return True

    def validate_observed(self, kind):
        """Checks for a source of tab 3 (observed data)."""
        tab, index, _ = self.observed_tabs[kind]
        if tab.inventory is None:
            return self._invalid(index, "Check available data first", "Press 'Check available data' first.")
        if not tab.selection():
            return self._invalid(index, "Nothing selected", "Check at least one dataset.")
        settings = tab.get_settings()
        if settings["site_ids"] is not None and not settings["site_ids"]:
            return self._invalid(
                index,
                "No stations selected",
                "Select stations on the map using \"Select Features\" tool, or clear 'Only stations selected on the map'.",
            )
        return True

    def validate_et(self):
        """Checks for tab 4 (evapotranspiration), then the Google Earth Engine setup steps."""
        settings = self.et_tab.get_settings()
        if settings["start_year"] > settings["end_year"]:
            return self._invalid(TAB_ET, "Invalid year range", "The first year must be on or before the last year.")
        if not settings["products"]:
            return self._invalid(TAB_ET, "No product selected", "Check OpenET, MODIS, or both.")
        if settings["polygon_names"] is not None:
            if not self.et_tab.has_check():
                return self._invalid(
                    TAB_ET, "Check available data first",
                    "Press 'Check available data' first.",
                )
            if not settings["polygon_names"]:
                return self._invalid(
                    TAB_ET, "No polygons selected",
                    "Select polygons on the map using \"Select Features\" tool, or clear 'Only polygons selected on the map'.",
                )
        return self.et_tab.confirm_setup()

    def validate_aorc(self):
        """Checks for tab 2 (gridded weather); ERA5-Land and CHIRPS also need the Earth Engine setup."""
        settings = self.get_settings()
        if settings["start_year"] > settings["end_year"]:
            return self._invalid(TAB_GRIDDED, "Invalid year range", "The first year must be on or before the last year.")
        try:
            ZoneInfo(settings["timezone"])
        except Exception:
            return self._invalid(TAB_AREA, "Timezone data unavailable", "The timezone database could not be loaded. Reinstall the plugin ZIP.")
        if not settings["variables"]:
            return self._invalid(TAB_GRIDDED, "No climate variables", "Select at least one variable.")
        if not settings["write_csv"] and not settings["write_swat"]:
            return self._invalid(TAB_GRIDDED, "No output selected", "Choose CSV, SWAT+ climate files, or both.")
        if (
            settings["dataset"] == "gridmet"
            and settings["write_swat"]
            and not any(variable in settings["variables"] for variable in ("pcp", "tmp", "slr", "wnd"))
        ):
            return self._invalid(
                TAB_GRIDDED,
                "No SWAT+ variables selected",
                "GRIDMET SWAT+ files need precipitation, temperature, solar radiation, or wind speed.",
            )
        if settings["write_csv"] and not settings["timesteps"]:
            return self._invalid(TAB_GRIDDED, "No time step", "Check Daily, Hourly, or both.")
        if settings["station_ids"] is not None:
            if self._grid_preview_layer() is None:
                return self._invalid(
                    TAB_GRIDDED, "Check available data first",
                    "Press 'Check available data', select stations on the map, then press Run.",
                )
            if not settings["station_ids"]:
                return self._invalid(
                    TAB_GRIDDED, "No stations selected",
                    "Select points on the map using \"Select Features\" tool, or clear 'Only stations selected on the map'.",
                )
        if settings["dataset"] in EARTH_ENGINE_DATASETS:
            return self.et_tab.confirm_setup(f"{GRIDDED_DATASETS[settings['dataset']]['name']} data")
        return True
