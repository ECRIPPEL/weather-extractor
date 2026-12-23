import math
import os
from importlib.util import find_spec

from qgis.PyQt.QtCore import QObject, QUrl, pyqtSignal
from qgis.PyQt.QtGui import QDesktopServices, QIcon
from qgis.PyQt.QtWidgets import QMessageBox
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsFillSymbol,
    QgsGeometry,
    QgsMarkerSymbol,
    QgsPointXY,
    QgsProject,
    QgsRectangle,
    QgsTask,
    QgsVectorLayer,
)

try:  # Qt6 (QGIS 4) moved QAction to QtGui; Qt5 (QGIS 3) has it in QtWidgets.
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction

from .dialog import EARTH_ENGINE_DATASETS, WeatherExtractorDialog
from .aoi_selection import union_polygon_features


# Ask for confirmation above this many stations.
LARGE_STATION_COUNT = 200
CELLS_PER_SQUARE_DEGREE = {
    "aorc": 120 * 120, "era5land": 10 * 10, "gridmet": 24 * 24,
    "chirps_rnl": 20 * 20, "chirps_sat": 20 * 20,
    "prism": 24 * 24, "tamsat": 711, "arc2": 10 * 10, "rfe2": 10 * 10,
}
# Name of each gridded dataset in task titles, messages, and layer names.
GRIDDED_NAMES = {
    "aorc": "AORC", "era5land": "ERA5-Land", "gridmet": "gridMET", "chirps_rnl": "CHIRPS 3.0 RNL",
    "chirps_sat": "CHIRPS 3.0 SAT", "prism": "PRISM", "tamsat": "TAMSAT",
    "arc2": "ARC2", "rfe2": "RFE2",
}
# Colour of the preview stations of each gridded dataset.
PREVIEW_COLORS = {
    "aorc": "31,120,180", "era5land": "106,61,154", "gridmet": "0,150,136",
    "chirps_rnl": "51,160,44",
    "chirps_sat": "51,160,44", "prism": "255,127,0",
    "tamsat": "117,80,123",
    "arc2": "166,97,26", "rfe2": "31,120,180",
}
KM_PER_DEGREE = 111.195
# Supplied by QGIS; NOAA AORC support dependencies (xarray, zarr...) are installed on first use.
GRIDDED_MODULES = ["numpy", "pandas", "shapely", "tzdata", "osgeo"]
USGS_MODULES = ["numpy", "pandas", "requests", "shapely", "osgeo"]
ET_MODULES = ["numpy", "pandas", "shapely"]
TASK_TITLES = {
    "aorc": "Weather Extractor: gridded weather",
    "grid_preview": "Weather Extractor: check available gridded data",
    "usgs_check": "Weather Extractor: check USGS data",
    "usgs": "Weather Extractor: USGS data",
    "hidroweb_check": "Weather Extractor: check HidroWeb data",
    "hidroweb": "Weather Extractor: HidroWeb data",
    "et": "Weather Extractor: evapotranspiration",
    "et_check": "Weather Extractor: check available evapotranspiration data",
    "deps": "Weather Extractor: install NOAA AORC dependencies",
}
RESULT_TITLES = {"aorc": "Gridded weather", "usgs": "USGS data", "hidroweb": "HidroWeb data", "et": "Evapotranspiration"}
CHECK_FUNCTIONS = {"usgs": "usgs_inventory", "hidroweb": "hidroweb_inventory"}
GRID_PREVIEW_GROUP = "Gridded data (preview)"
ET_CHECK_GROUP = "Evapotranspiration (preview)"
# Name of the single region of tab 5 when the whole area of interest is one series.
WHOLE_AREA = "area of interest"
# Tab 5 check layer, one point at the centroid of each polygon: ET data -> (legend label, color).
ET_DATA_STYLES = {
    "all": ("Data for every product", "51,160,44"),
    "some": ("Data for some products", "255,127,0"),
    "none": ("No data", "150,150,150"),
}
# Tab 2 grid modes with one station per point (as aorc_processing.POINT_MODES).
POINT_MODES = ("points", "centroids")


class _TaskProgressBridge(QObject):
    progress = pyqtSignal(float, str)


class _BackgroundTask(QgsTask):
    """Runs ``function(progress=..., is_canceled=...)`` outside the GUI thread."""

    def __init__(self, kind, function, finished_callback, progress_bridge):
        super().__init__(TASK_TITLES[kind], QgsTask.Flag.CanCancel)
        self.kind = kind
        self.function = function
        self.finished_callback = finished_callback
        self.progress_bridge = progress_bridge
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self.function(
                progress=lambda percent, message: (
                    self.setProgress(percent),
                    self.progress_bridge.progress.emit(percent, message),
                ),
                is_canceled=self.isCanceled,
            )
            return True
        except Exception as exc:
            self.error = exc
            return False

    def finished(self, successful):
        self.finished_callback(self.kind, successful, self.result, self.error)


class WeatherExtractorPlugin:
    """QGIS interface for the Weather Extractor tabs."""

    MENU_NAME = "&Weather Extractor"

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.task = None
        self._task_active = False
        self.action = None
        self.dialog = None
        self.progress_bridge = None
        # Settings of the NOAA AORC extraction waiting for its dependencies.
        self._pending_extraction = None
        self._pending_preview = None
        # (name, geometry) of the polygons of the last tab 5 check, drawn on the map when it ends.
        self._et_check_regions = []

    def initGui(self):
        self.action = QAction(
            QIcon(os.path.join(self.plugin_dir, "icon.svg")),
            "Open Weather Extractor",
            self.iface.mainWindow(),
        )
        self.action.triggered.connect(self.run)
        self.iface.addPluginToMenu(self.MENU_NAME, self.action)

    def unload(self):
        self._cancel_task()
        if self.dialog is not None:
            self.dialog.close()
            self.dialog = None
        if self.action is None:
            return
        self.iface.removePluginMenu(self.MENU_NAME, self.action)
        self.action = None

    def run(self):
        if self.dialog is not None and self.dialog.isVisible():
            self.dialog.raise_()
            self.dialog.activateWindow()
            return
        dialog = WeatherExtractorDialog(self.iface, self.iface.mainWindow())
        dialog.extractionRequested.connect(self._start_extraction)
        dialog.gridPreviewRequested.connect(self._start_grid_preview)
        dialog.gridPreviewInvalidated.connect(self._clear_grid_preview)
        dialog.usgsCheckRequested.connect(lambda settings: self._start_check("usgs", settings))
        dialog.hidrowebCheckRequested.connect(lambda settings: self._start_check("hidroweb", settings))
        dialog.etCheckRequested.connect(self._start_et_check)
        dialog.et_tab.checkInvalidated.connect(self._clear_et_check)
        dialog.cancelRequested.connect(self._cancel_extraction)
        dialog.finished.connect(self._dialog_closed)
        self.dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _dialog_closed(self, _result):
        self._cancel_task()
        self.dialog = None

    def _cancel_task(self):
        task = self.task
        if task is None or not self._task_active:
            self.task = None
            self._task_active = False
            return
        try:
            task.cancel()
        except RuntimeError:
            self.task = None
            self._task_active = False

    def _cancel_extraction(self):
        self._cancel_task()

    def _missing_modules(self, modules, title):
        missing = [package for package in modules if find_spec(package) is None]
        if missing:
            QMessageBox.critical(
                self.iface.mainWindow(),
                title,
                "Some Python modules that QGIS normally includes could not be loaded. "
                "Update or reinstall QGIS (3.40 or later). Missing modules:\n\n"
                + ", ".join(missing)
                + "\n\nIf the problem persists, include this list when reporting the issue.",
            )
        return missing

    def _launch(self, kind, function, progress_slot):
        if self.action is not None:
            self.action.setEnabled(False)
        self.progress_bridge = _TaskProgressBridge(self.dialog)
        self.progress_bridge.progress.connect(progress_slot)
        self.task = _BackgroundTask(kind, function, self._task_finished, self.progress_bridge)
        self._task_active = True
        try:
            QgsApplication.taskManager().addTask(self.task)
        except Exception:
            self.task = None
            self._task_active = False
            raise

    # -- Availability checks (USGS and HidroWeb tabs) ------------------------

    def _start_check(self, kind, settings):
        dialog = self.dialog
        if dialog is None or self._task_active:
            return
        if self._missing_modules(USGS_MODULES, "Data dependencies are missing"):
            return
        try:
            geometry = self._get_aoi_geometry(settings, show=False)
        except Exception as exc:
            QMessageBox.critical(self.iface.mainWindow(), "Invalid area of interest", str(exc))
            return
        from importlib import import_module

        check_availability = import_module(f".{CHECK_FUNCTIONS[kind]}", __package__).check_availability
        dialog.set_checking(True, kind)
        self._launch(
            f"{kind}_check",
            lambda progress, is_canceled: check_availability(
                dict(settings[kind], parallel_workers=settings["parallel_workers"]), geometry, progress, is_canceled
            ),
            dialog.observed_tabs[kind][0].set_check_progress,
        )

    def _start_grid_preview(self, settings):
        dialog = self.dialog
        if dialog is None or self._task_active:
            return
        if self._missing_modules(GRIDDED_MODULES, "Gridded data dependencies are missing"):
            return
        try:
            geometry = self._get_aoi_geometry(settings, show=False)
            settings = self._with_grid_points(settings)
        except Exception as exc:
            QMessageBox.critical(self.iface.mainWindow(), "Invalid area of interest", str(exc))
            return
        # The preview shows every station, so the map selection can choose among them.
        estimate = self._estimate_station_count(dict(settings, station_ids=None), geometry)
        if estimate > LARGE_STATION_COUNT:
            answer = QMessageBox.question(
                self.iface.mainWindow(),
                "Many stations",
                f"About {estimate:,} stations will be added to the map. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        if settings.get("dataset", "aorc") == "aorc":
            from .dependencies import missing

            if missing():
                self._install_aorc_dependencies(settings, operation="preview")
                return

        try:
            dataset = settings.get("dataset", "aorc")
            if dataset in EARTH_ENGINE_DATASETS:
                from .et_processing import connect, import_earth_engine
                from .et_tab import earth_engine_library_paths

                ee = import_earth_engine(earth_engine_library_paths())
                project = settings["et"]["project"]

                def function(progress, is_canceled):
                    from .grid_preview import build_preview

                    connect(ee, project, progress)
                    projection, fetcher = self._earth_engine_access(ee, dataset, is_canceled)
                    progress(50.0, f"Finding the {GRIDDED_NAMES[dataset]} cells over land...")
                    return build_preview(
                        settings, geometry, projection=projection, fetcher=fetcher,
                        is_canceled=is_canceled,
                    )
            elif dataset == "aorc":
                from .grid_preview import build_preview

                def function(progress, is_canceled):
                    progress(10.0, "Reading AORC grid metadata...")
                    if is_canceled():
                        raise InterruptedError("The check of available gridded data was canceled.")
                    return build_preview(settings, geometry, is_canceled=is_canceled)
            elif dataset in ("tamsat", "arc2", "rfe2"):
                from .grid_preview import build_preview

                def function(progress, is_canceled):
                    if is_canceled():
                        raise InterruptedError("The check of available gridded data was canceled.")
                    source = {
                        "tamsat": "TAMSAT NetCDF file",
                        "arc2": "ARC2 binary grid",
                        "rfe2": "RFE2 binary grid",
                    }[dataset]
                    progress(10.0, f"Reading one {source} to check native-grid cells...")
                    return build_preview(settings, geometry, is_canceled=is_canceled)
            else:
                raise ValueError(f"Unknown gridded dataset: {dataset}")
        except Exception as exc:
            dialog.grid_preview_status.setText(f"Check could not start: {exc}")
            QMessageBox.critical(
                self.iface.mainWindow(), "Check of available data unavailable", str(exc)
            )
            return

        dialog.set_grid_previewing(True)
        dialog.set_progress(0, "Checking available gridded data...")
        try:
            self._launch("grid_preview", function, dialog.set_progress)
        except Exception:
            dialog.set_grid_previewing(False)
            raise

    # -- Extractions ---------------------------------------------------------

    def _start_extraction(self, settings):
        dialog = self.dialog
        if dialog is None:
            return
        if settings.get("kind") == "usgs":
            self._start_usgs_extraction(settings)
            return
        if settings.get("kind") == "hidroweb":
            self._start_hidroweb_extraction(settings)
            return
        if settings.get("kind") == "et":
            self._start_et_extraction(settings)
            return
        if self._missing_modules(GRIDDED_MODULES, "Gridded data dependencies are missing"):
            dialog.set_running(False)
            dialog.set_progress(0, "Python modules of QGIS could not be loaded.")
            return
        # NOAA AORC needs packages QGIS lacks; install them once before continuing.
        if settings.get("dataset", "aorc") == "aorc":
            from .dependencies import missing

            if missing():
                self._install_aorc_dependencies(settings)
                return
        try:
            geometry = self._get_aoi_geometry(settings)
            settings = self._with_grid_points(settings)
        except Exception as exc:
            dialog.set_running(False)
            dialog.set_progress(0, "The selected area could not be prepared.")
            QMessageBox.critical(
                self.iface.mainWindow(), "Invalid area of interest", str(exc)
            )
            return

        estimate = self._estimate_station_count(settings, geometry)
        if estimate > LARGE_STATION_COUNT:
            answer = QMessageBox.question(
                self.iface.mainWindow(),
                "Many stations",
                f"About {estimate:,} stations, with files for each. This may take long. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                dialog.set_running(False)
                dialog.set_progress(0, "Ready to extract.")
                return

        dataset = settings.get("dataset", "aorc")
        if dataset in EARTH_ENGINE_DATASETS:
            from .chirps_processing import extract_chirps
            from .era5_processing import extract_era5
            from .et_processing import import_earth_engine
            from .et_tab import earth_engine_library_paths

            # The Earth Engine setup was confirmed by the dialog; the project is the one of tab 5.
            try:
                ee = import_earth_engine(earth_engine_library_paths())
            except Exception as exc:
                dialog.set_running(False)
                dialog.set_progress(0, "Ready to extract.")
                QMessageBox.critical(self.iface.mainWindow(), "Google Earth Engine unavailable", str(exc))
                return
            ee_settings = dict(settings, project=settings["et"]["project"])
            if dataset == "era5land":
                extract = extract_era5
            elif dataset == "gridmet":
                from .gridmet_processing import extract_gridmet

                extract = extract_gridmet
            elif dataset == "prism":
                from .prism_processing import extract_prism

                extract = extract_prism
            else:
                extract = extract_chirps

            def function(progress, is_canceled):
                return extract(ee_settings, geometry, progress=progress, is_canceled=is_canceled, ee_module=ee)
        elif dataset == "aorc":
            from .aorc_processing import extract_aorc

            def function(progress, is_canceled):
                return extract_aorc(settings, geometry, progress=progress, is_canceled=is_canceled)
        elif dataset == "tamsat":
            from .tamsat_processing import extract_tamsat

            def function(progress, is_canceled):
                return extract_tamsat(settings, geometry, progress=progress, is_canceled=is_canceled)
        elif dataset in ("arc2", "rfe2"):
            from .africa_precipitation_processing import extract_africa_precipitation

            def function(progress, is_canceled):
                return extract_africa_precipitation(
                    settings, geometry, progress=progress, is_canceled=is_canceled
                )
        else:
            raise ValueError(f"Unknown gridded dataset: {dataset}")

        try:
            self._launch("aorc", function, dialog.set_progress)
        except Exception:
            dialog.set_running(False)
            raise
        self._running_message()

    def _start_usgs_extraction(self, settings):
        dialog = self.dialog
        if self._missing_modules(USGS_MODULES, "Data dependencies are missing"):
            dialog.set_running(False)
            return
        from .usgs_export import extract_usgs

        usgs_settings = dict(
            settings["usgs"], output_dir=settings["output_dir"], target_crs=settings["target_crs"],
            timezone=settings["timezone"], parallel_workers=settings["parallel_workers"],
        )
        inventory = dialog.usgs_tab.inventory
        try:
            self._launch(
                "usgs",
                lambda progress, is_canceled: extract_usgs(
                    usgs_settings, inventory, progress, is_canceled
                ),
                dialog.set_progress,
            )
        except Exception:
            dialog.set_running(False)
            raise
        self._running_message()

    def _start_hidroweb_extraction(self, settings):
        dialog = self.dialog
        if self._missing_modules(USGS_MODULES, "HidroWeb data dependencies are missing"):
            dialog.set_running(False)
            return
        from .hidroweb_export import extract_hidroweb

        hidroweb_settings = dict(
            settings["hidroweb"], output_dir=settings["output_dir"], target_crs=settings["target_crs"],
            parallel_workers=settings["parallel_workers"],
        )
        inventory = dialog.hidroweb_tab.inventory
        try:
            self._launch(
                "hidroweb",
                lambda progress, is_canceled: extract_hidroweb(
                    hidroweb_settings, inventory, progress, is_canceled
                ),
                dialog.set_progress,
            )
        except Exception:
            dialog.set_running(False)
            raise
        self._running_message()

    def _start_et_extraction(self, settings):
        dialog = self.dialog
        if self._missing_modules(ET_MODULES, "Evapotranspiration dependencies are missing"):
            dialog.set_running(False)
            return
        from .et_processing import extract_et, import_earth_engine
        from .et_tab import earth_engine_library_paths

        import shapely

        try:
            geometry, regions = self._et_regions(settings)
        except Exception as exc:
            dialog.set_running(False)
            QMessageBox.critical(self.iface.mainWindow(), "Invalid area of interest", str(exc))
            return
        # 'Only polygons selected on the map': the polygons selected on the check layer.
        names = settings["et"].get("polygon_names")
        if names is not None:
            regions = [region for region in regions if region[0] in set(names)]
            if not regions:
                dialog.set_running(False)
                dialog.set_progress(0, "Ready to extract.")
                QMessageBox.warning(
                    self.iface.mainWindow(), "No polygons selected",
                    "The selected polygons are not in this area. Check available data again.",
                )
                return
        # One series per polygon (each area of interest), or the mean over the whole area.
        polygons = None
        if settings["et"].get("area_mode") == "polygons":
            polygons = regions
            geometry = shapely.union_all([region for _, region in regions])
        products = self._products_in_coverage(settings["et"]["products"], regions)
        if not products:
            dialog.set_running(False)
            dialog.set_progress(0, "Ready to extract.")
            return
        # Earth Engine is first touched here; the tab already checked the setup steps.
        try:
            ee = import_earth_engine(earth_engine_library_paths())
        except Exception as exc:
            dialog.set_running(False)
            QMessageBox.critical(self.iface.mainWindow(), "Google Earth Engine unavailable", str(exc))
            return
        et_settings = dict(
            settings["et"], products=products, output_dir=settings["output_dir"],
            parallel_workers=settings["parallel_workers"],
        )
        try:
            self._launch(
                "et",
                lambda progress, is_canceled: extract_et(
                    et_settings, geometry, progress, is_canceled, ee_module=ee, polygons=polygons
                ),
                dialog.set_progress,
            )
        except Exception:
            dialog.set_running(False)
            raise
        self._running_message()

    def _et_regions(self, settings):
        """Tab 5 regions as (name, geometry): each polygon of tab 1, or the whole area as one."""
        geometry = self._get_aoi_geometry(settings, show=False)
        if settings["et"].get("area_mode") == "polygons":
            return geometry, self._aoi_features(settings, show=False)[1]
        return geometry, [(WHOLE_AREA, geometry)]

    def _start_et_check(self, settings):
        """Tab 5 'Check available data': months with OpenET and MODIS images, per polygon."""
        dialog = self.dialog
        if dialog is None or self._task_active:
            return
        if self._missing_modules(ET_MODULES, "Evapotranspiration dependencies are missing"):
            return
        from .et_processing import check_availability, import_earth_engine
        from .et_tab import earth_engine_library_paths

        try:
            _geometry, regions = self._et_regions(settings)
        except Exception as exc:
            QMessageBox.critical(self.iface.mainWindow(), "Invalid area of interest", str(exc))
            return
        try:
            ee = import_earth_engine(earth_engine_library_paths())
        except Exception as exc:
            QMessageBox.critical(self.iface.mainWindow(), "Google Earth Engine unavailable", str(exc))
            return
        et_settings = dict(settings["et"])
        self._et_check_regions = regions
        dialog.set_et_checking(True)
        try:
            self._launch(
                "et_check",
                lambda progress, is_canceled: check_availability(
                    et_settings, regions, progress, is_canceled, ee_module=ee
                ),
                dialog.et_tab.set_check_progress,
            )
        except Exception:
            dialog.set_et_checking(False)
            raise

    def _et_check_finished(self, successful, result, error):
        dialog = self.dialog
        if dialog is None:
            return
        dialog.set_et_checking(False)
        if successful:
            self._show_et_check(result)
            dialog.et_tab.set_check_result(result["headline"], result["summary"])
        elif error is not None and not isinstance(error, InterruptedError):
            dialog.et_tab.set_check_result(f"Check failed: {error}", "")
            QMessageBox.critical(self.iface.mainWindow(), "Evapotranspiration check failed", str(error))
        else:
            dialog.et_tab.set_check_result("Check canceled.", "")

    def _show_et_check(self, result):
        """A point at the centroid of each checked polygon, as the station previews of the other tabs.

        Colored by the ET data of the polygon; the points selected on the map are the polygons Run downloads.
        """
        from qgis.core import QgsCategorizedSymbolRenderer, QgsRendererCategory

        self._clear_et_check()
        project = QgsProject.instance()
        group = project.layerTreeRoot().insertGroup(0, ET_CHECK_GROUP)
        products = result["products"]
        fields = "&".join(
            ["field=polygon:string"] + [f"field={product}_months:integer" for product in products] + ["field=data:string"]
        )
        layer = QgsVectorLayer(f"Point?crs=EPSG:4326&{fields}", "Evapotranspiration data (preview)", "memory")
        geometries = dict(self._et_check_regions)
        features = []
        for row in result["regions"]:
            feature = QgsFeature(layer.fields())
            feature.setAttributes(
                [row["name"]] + [row["months"][product] for product in products] + [ET_DATA_STYLES[row["status"]][0]]
            )
            centroid = geometries[row["name"]].centroid
            feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(centroid.x, centroid.y)))
            features.append(feature)
        layer.dataProvider().addFeatures(features)
        layer.updateExtents()
        categories = [
            QgsRendererCategory(
                label,
                QgsMarkerSymbol.createSimple(
                    {"name": "circle", "color": color, "size": "2.6", "outline_color": "60,60,60"}
                ),
                label,
            )
            for label, color in ET_DATA_STYLES.values()
        ]
        layer.setRenderer(QgsCategorizedSymbolRenderer("data", categories))
        project.addMapLayer(layer, False)
        group.addLayer(layer)
        self.iface.setActiveLayer(layer)
        self.iface.zoomToActiveLayer()
        if self.dialog is not None:
            self.dialog.et_tab.set_check_layer(layer.id())

    def _clear_et_check(self):
        if self.dialog is not None:
            self.dialog.et_tab.set_check_layer(None)
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        group = root.findGroup(ET_CHECK_GROUP)
        if group is None:
            return
        for node in group.findLayers():
            project.removeMapLayer(node.layerId())
        root.removeChildNode(group)

    def _products_in_coverage(self, products, regions):
        """OpenET exists only in the contiguous US: ask before a run that would leave it blank.

        Returns the products to download, or [] when the run is canceled.
        """
        from .et_processing import MODIS, OPENET, outside_openet

        if OPENET not in products:
            return list(products)
        outside = outside_openet(regions)
        if not outside:
            return list(products)
        coverage = "OpenET covers only the contiguous United States"
        if len(outside) == len(regions):
            if MODIS not in products:
                QMessageBox.warning(
                    self.iface.mainWindow(), "Outside OpenET coverage",
                    f"{coverage}. Check MODIS dataset.",
                )
                return []
            answer = QMessageBox.question(
                self.iface.mainWindow(), "Outside OpenET coverage",
                f"{coverage}. Download MODIS only?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes,
            )
            return [MODIS] if answer == QMessageBox.StandardButton.Yes else []
        answer = QMessageBox.question(
            self.iface.mainWindow(), "Partly outside OpenET coverage",
            f"{len(outside)} of {len(regions)} polygons are outside the contiguous United States and will have "
            "no OpenET values. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes,
        )
        return list(products) if answer == QMessageBox.StandardButton.Yes else []

    def _install_aorc_dependencies(self, settings, operation="extraction"):
        """Ask, then install NOAA AORC dependencies before extraction or preview."""
        dialog = self.dialog
        answer = QMessageBox.question(
            self.iface.mainWindow(),
            "Install AORC libraries",
            "AORC needs a few Python libraries (about 3 MB, installed once). Install now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            if operation == "preview":
                dialog.set_grid_previewing(False)
                dialog.grid_preview_status.setText("Checking AORC data requires the optional data dependencies.")
            else:
                dialog.set_running(False)
                dialog.set_progress(0, "Ready to extract.")
            return
        from .dependencies import install

        if operation == "preview":
            self._pending_preview = settings
            dialog.set_grid_previewing(True)
        else:
            self._pending_extraction = settings
        try:
            self._launch(
                "deps",
                lambda progress, is_canceled: {"folder": install(progress=progress, is_canceled=is_canceled)},
                dialog.set_progress,
            )
        except Exception:
            self._pending_extraction = None
            self._pending_preview = None
            if operation == "preview":
                dialog.set_grid_previewing(False)
            else:
                dialog.set_running(False)
            raise

    def _dependencies_finished(self, successful, error):
        dialog = self.dialog
        settings, self._pending_extraction = self._pending_extraction, None
        preview_settings, self._pending_preview = self._pending_preview, None
        if dialog is None:
            return
        if successful and preview_settings is not None:
            dialog.set_progress(0, "Weather Extractor dependencies installed. Checking available data...")
            self._start_grid_preview(preview_settings)
            return
        if successful and settings is not None:
            # The dialog is still running: go on with the extraction that asked for the libraries.
            dialog.set_progress(0, "Weather Extractor dependencies installed. Starting the AORC extraction...")
            self._start_extraction(settings)
            return
        dialog.set_running(False)
        dialog.set_grid_previewing(False)
        if error is not None and not isinstance(error, InterruptedError):
            dialog.set_progress(0, "Weather Extractor could not install the NOAA AORC dependencies.")
            QMessageBox.critical(
                self.iface.mainWindow(), "Libraries not installed", f"{error}"
            )
        else:
            dialog.set_progress(0, "Installation canceled.")

    def _running_message(self):
        self.iface.messageBar().pushInfo(
            "Weather Extractor",
            "Extraction is running. Progress and cancellation are available in the Weather Extractor window.",
        )

    @staticmethod
    def _earth_engine_access(ee, dataset, is_canceled):
        """(projection, fetcher) of a gridded dataset read through Earth Engine."""
        if dataset != "era5land":
            if dataset == "gridmet":
                from .gridmet_processing import earth_engine_access

                return earth_engine_access(ee, is_canceled)
            if dataset == "prism":
                from .prism_processing import earth_engine_access

                return earth_engine_access(ee, is_canceled)
            from .chirps_processing import earth_engine_access

            return earth_engine_access(ee, dataset, is_canceled)
        from .era5_processing import grid_projection, region_table
        from .et_processing import _with_retries

        projection = _with_retries(lambda: grid_projection(ee), is_canceled)
        crs, transform = projection

        def fetcher(points, start, end, bands):
            return region_table(ee, crs, transform, points, start, end, bands)

        return projection, fetcher

    @staticmethod
    def _estimate_station_count(settings, geometry):
        mode = settings["grid_mode"]
        if settings.get("station_ids") is not None:
            return len(settings["station_ids"])
        if mode == "single":
            return 1
        if mode in POINT_MODES:
            return len(settings.get("points") or [])
        if mode == "original":
            return int(geometry.area * CELLS_PER_SQUARE_DEGREE[settings.get("dataset", "aorc")])
        cos_lat = max(math.cos(math.radians(geometry.centroid.y)), 0.01)
        area_km2 = geometry.area * KM_PER_DEGREE**2 * cos_lat
        return int(math.ceil(area_km2 / float(settings["block_km"]) ** 2))

    # -- Completion ------------------------------------------------------------

    def _task_finished(self, kind, successful, result, error):
        self.task = None
        self._task_active = False
        self.progress_bridge = None
        if self.action is not None:
            self.action.setEnabled(True)
        dialog = self.dialog
        if kind == "et_check":
            self._et_check_finished(successful, result, error)
            return
        if kind.endswith("_check"):
            self._check_finished(kind[: -len("_check")], successful, result, error)
            return
        if kind == "grid_preview":
            self._grid_preview_finished(successful, result, error)
            return
        if kind == "deps":
            self._dependencies_finished(successful, error)
            return
        if dialog is not None:
            dialog.set_running(False)
        title = RESULT_TITLES[kind]
        if successful:
            if kind == "aorc":
                self._load_aorc_layers(result)
            elif kind == "et":
                self._et_finished(result)
            elif kind == "hidroweb":
                self._load_hidroweb_layers(result)
            else:
                self._load_usgs_layers(result)
        elif error is not None and not isinstance(error, InterruptedError):
            if dialog is not None:
                dialog.set_progress(0, f"Extraction failed: {error}")
            QMessageBox.critical(self.iface.mainWindow(), f"{title} extraction failed", f"{error}")
        else:
            if dialog is not None:
                dialog.set_progress(0, "Extraction canceled. Any completed outputs are retained.")
            QMessageBox.information(
                self.iface.mainWindow(),
                f"{title} extraction canceled",
                "The extraction was canceled. Any outputs already written may be incomplete.",
            )

    def _grid_preview_finished(self, successful, result, error):
        dialog = self.dialog
        if dialog is None:
            return
        dialog.set_grid_previewing(False)
        if successful:
            self._show_grid_preview(result)
            dialog.grid_preview_status.setText(result["headline"])
            dialog.grid_preview_status.setToolTip(result["summary"])
            message = (
                "Check complete; no weather time series was downloaded."
                if result.get("dataset") in ("prism", "tamsat", "arc2", "rfe2")
                else "Check complete; no weather data was downloaded."
            )
            dialog.set_progress(100, message)
        elif error is not None and not isinstance(error, InterruptedError):
            dialog.grid_preview_status.setText(f"Check failed: {error}")
            dialog.set_progress(0, "Check of available data failed.")
            QMessageBox.critical(self.iface.mainWindow(), "Check of available gridded data failed", str(error))
        else:
            dialog.grid_preview_status.setText("Check canceled.")
            dialog.set_progress(0, "Check canceled.")

    def _show_grid_preview(self, result):
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        group = root.findGroup(GRID_PREVIEW_GROUP)
        if group is not None:
            for node in group.findLayers():
                project.removeMapLayer(node.layerId())
        else:
            group = root.insertGroup(0, GRID_PREVIEW_GROUP)

        layer = QgsVectorLayer(
            "Point?crs=EPSG:4326&field=station:string&field=cells:integer",
            f"{GRIDDED_NAMES[result['dataset']]} station locations (preview)",
            "memory",
        )
        features = []
        for station in result["stations"]:
            feature = QgsFeature(layer.fields())
            feature.setAttributes([station["station"], station["cells"]])
            feature.setGeometry(
                QgsGeometry.fromPointXY(QgsPointXY(station["lon"], station["lat"]))
            )
            features.append(feature)
        layer.dataProvider().addFeatures(features)
        layer.updateExtents()
        color = PREVIEW_COLORS[result["dataset"]]
        layer.renderer().setSymbol(
            QgsMarkerSymbol.createSimple({"name": "circle", "color": color, "size": "2.6"})
        )
        project.addMapLayer(layer, False)
        group.addLayer(layer)
        self.iface.setActiveLayer(layer)
        self.iface.zoomToActiveLayer()
        # 'Only stations selected on the map' of tab 2 reads the selection of this layer.
        if self.dialog is not None:
            self.dialog.set_grid_preview_layer(layer.id())

    def _clear_grid_preview(self):
        if self.dialog is not None:
            self.dialog.set_grid_preview_layer(None)
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        group = root.findGroup(GRID_PREVIEW_GROUP)
        if group is None:
            return
        for node in group.findLayers():
            project.removeMapLayer(node.layerId())
        if not group.children():
            root.removeChildNode(group)

    def _check_finished(self, kind, successful, inventory, error):
        dialog = self.dialog
        if dialog is None:
            return
        tab = dialog.observed_tabs[kind][0]
        dialog.set_checking(False, kind)
        if successful:
            tab.set_inventory(inventory)
            if getattr(inventory, "failed_queries", 0):
                QMessageBox.warning(
                    self.iface.mainWindow(),
                    "Check incomplete",
                    f"The server refused {inventory.failed_queries} queries; some stations may be missing. "
                    "Try again in a few minutes.",
                )
        elif error is not None and not isinstance(error, InterruptedError):
            tab.check_status.setText(f"Check failed: {error}")
            QMessageBox.critical(self.iface.mainWindow(), f"{RESULT_TITLES[kind]} check failed", f"{error}")
        else:
            tab.check_status.setText("Check canceled.")

    def _completion_message(self, title, text, result):
        warnings = ""
        if result.get("warnings_file"):
            count = len(result.get("warnings", []))
            warnings = (
                f"\n\n{count} warning(s): see warnings.txt."
            )
        message = QMessageBox(
            QMessageBox.Icon.Information, title, text + warnings, QMessageBox.StandardButton.Ok, self.iface.mainWindow()
        )
        open_folder = message.addButton("Open output folder", QMessageBox.ButtonRole.ActionRole)
        message.exec()
        if message.clickedButton() == open_folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(result["output_dir"])))

    def _load_aorc_layers(self, result):
        dialog = self.dialog
        gpkg = str(result["gpkg"])
        label = result["label"]
        name = GRIDDED_NAMES[result.get("dataset", "aorc")]
        areas = QgsVectorLayer(f"{gpkg}|layername=station_areas", f"{name} station areas ({label})", "ogr")
        stations = QgsVectorLayer(f"{gpkg}|layername=stations", f"{name} weather stations ({label})", "ogr")
        if not stations.isValid():
            if dialog is not None:
                dialog.set_progress(100, "Extraction complete, but the station point layer could not be loaded.")
            QMessageBox.warning(
                self.iface.mainWindow(),
                "Station layer unavailable",
                f"Weather data was extracted, but QGIS could not load {gpkg}.",
            )
            return
        project = QgsProject.instance()
        # Keep each run's layers together in a group named after its folder.
        group = project.layerTreeRoot().insertGroup(0, f"{name} {label}")
        project.addMapLayer(stations, False)
        group.addLayer(stations)
        if areas.isValid():
            areas.renderer().setSymbol(
                QgsFillSymbol.createSimple(
                    {"color": "0,0,0,0", "outline_color": "31,120,180", "outline_width": "0.4"}
                )
            )
            project.addMapLayer(areas, False)
            group.addLayer(areas)
        self.iface.setActiveLayer(stations)
        self.iface.zoomToActiveLayer()
        if dialog is not None:
            dialog.set_progress(100, f"Complete: {result['station_count']} station point(s) loaded into QGIS.")
        self._completion_message(
            f"{name} download complete",
            f"{result['station_count']} station(s) saved in {result['output_dir']}.",
            result,
        )

    def _et_finished(self, result):
        dialog = self.dialog
        if dialog is not None:
            dialog.set_progress(100, f"Complete: {result['months']} months of evapotranspiration.")
        self._completion_message(
            "Evapotranspiration download complete",
            f"{result['months']} months for {result['polygons']} polygon(s) saved in {result['output_dir']}."
            if result.get("polygons")
            else f"{result['months']} months saved in {result['output_dir']}.",
            result,
        )

    def _load_usgs_layers(self, result):
        dialog = self.dialog
        gpkg = str(result["gpkg"])
        label = result["label"]
        project = QgsProject.instance()
        group = project.layerTreeRoot().insertGroup(0, f"USGS data {label}")
        from .usgs_catalog import LAYER_CHANNEL, QUALITY, QUANTITY
        from .usgs_export import LAYER_NAMES
        from .usgs_tab import LAYER_STYLES

        # Channel geometry first, so its dash is drawn on top of the station triangles.
        for key in (LAYER_CHANNEL, QUANTITY, QUALITY):
            name = LAYER_NAMES[key]
            if name not in result["layers"]:
                continue
            title, style = LAYER_STYLES[key]
            layer = QgsVectorLayer(f"{gpkg}|layername={name}", f"{title} ({label})", "ogr")
            if layer.isValid():
                layer.renderer().setSymbol(QgsMarkerSymbol.createSimple(style))
                project.addMapLayer(layer, False)
                group.addLayer(layer)
        if dialog is not None:
            dialog.set_progress(
                100,
                f"Complete: {result['station_count']} quantity station(s) and "
                f"{result['point_count']} water-quality point(s).",
            )
        self._completion_message(
            "USGS download complete",
            f"{result['station_count']} station(s) and {result['point_count']} water-quality point(s) "
            f"saved in {result['output_dir']}.{self._excluded_text(result)}",
            result,
        )
        if dialog is not None:
            dialog.usgs_tab.keep_downloaded(result["downloaded"])

    @staticmethod
    def _excluded_text(result):
        count = result.get("excluded", 0)
        if not count:
            return ""
        return f"\n\n{count} station(s) had no data and will be removed from the map."

    def _load_hidroweb_layers(self, result):
        dialog = self.dialog
        gpkg = str(result["gpkg"])
        label = result["label"]
        project = QgsProject.instance()
        group = project.layerTreeRoot().insertGroup(0, f"HidroWeb data {label}")
        from .hidroweb_catalog import LAYER_NAMES, RAIN, STREAMFLOW
        from .hidroweb_tab import LAYER_STYLES

        for key in (STREAMFLOW, RAIN):
            name = LAYER_NAMES[key]
            if name not in result["layers"]:
                continue
            title, style = LAYER_STYLES[key]
            layer = QgsVectorLayer(f"{gpkg}|layername={name}", f"{title} ({label})", "ogr")
            if layer.isValid():
                layer.renderer().setSymbol(QgsMarkerSymbol.createSimple(style))
                project.addMapLayer(layer, False)
                group.addLayer(layer)
        counts = (
            f"{result['station_count']} streamflow station(s) and {result['gauge_count']} rain gauge(s)"
        )
        if dialog is not None:
            dialog.set_progress(100, f"Complete: {counts}.")
        self._completion_message(
            "HidroWeb download complete",
            f"{counts} saved in {result['output_dir']}.{self._excluded_text(result)}",
            result,
        )
        if dialog is not None:
            dialog.hidroweb_tab.keep_downloaded(result["downloaded"])

    def _aoi_features(self, settings, show=True):
        """The features of tab 1 in EPSG:4326: ("polygons" or "points", [(name, shapely geometry)]).

        A polygon layer may hold several areas of interest; with 'Use only polygons selected on
        the map', only the selected ones count. ``show`` adds/zooms the input on the map.
        """
        import shapely

        from .aoi_selection import name_field, unique_names

        destination = QgsCoordinateReferenceSystem("EPSG:4326")
        if settings["source"] == "bounds":
            bounds = settings["bounds"]
            crs = QgsCoordinateReferenceSystem(settings["bounds_crs"])
            if not crs.isValid():
                raise ValueError("The bounding-coordinate CRS is not valid.")
            rectangle = QgsGeometry.fromRect(
                QgsRectangle(
                    bounds["west"], bounds["south"], bounds["east"], bounds["north"]
                )
            )
            if show:
                layer = QgsVectorLayer("Polygon", "Weather Extractor coordinate AOI", "memory")
                layer.setCrs(crs)
                feature = QgsFeature(layer.fields())
                feature.setGeometry(QgsGeometry(rectangle))
                layer.dataProvider().addFeatures([feature])
                layer.updateExtents()
                QgsProject.instance().addMapLayer(layer)
                self.iface.setActiveLayer(layer)
                self.iface.zoomToActiveLayer()
            geographic = rectangle.densifyByCount(50)
            geographic.transform(
                QgsCoordinateTransform(crs, destination, QgsProject.instance())
            )
            return "polygons", [("area", shapely.from_wkb(bytes(geographic.asWkb())))]

        points = settings["source"] == "points_file"
        kind = "points" if points else "polygons"
        opened = False
        if settings["source"] == "selected_layer" or (points and settings.get("layer_id")):
            layer = QgsProject.instance().mapLayer(settings["layer_id"])
            if layer is None or not layer.isValid():
                raise ValueError("The selected layer is no longer available.")
        else:
            path = settings["points_file"] if points else settings["shapefile"]
            layer = QgsVectorLayer(path, "Weather Extractor AOI", "ogr")
            if not layer.isValid():
                raise ValueError("QGIS could not open the AOI file.")
            opened = True
        wanted = Qgis.GeometryType.Point if points else Qgis.GeometryType.Polygon
        if layer.geometryType() != wanted:
            raise ValueError(f"The area of interest must be a {kind[:-1]} layer or file.")
        if not layer.crs().isValid():
            raise ValueError("The AOI layer must have a defined CRS.")
        if opened and show:
            QgsProject.instance().addMapLayer(layer)
        transform = QgsCoordinateTransform(
            layer.crs(), destination, QgsProject.instance()
        )
        selected_feature_ids = None if points else settings.get("subbasin_feature_ids")
        selected_feature_ids = (
            set(selected_feature_ids) if selected_feature_ids is not None else None
        )
        field = name_field(layer.fields().names())
        names, geometries = [], []
        for feature in layer.getFeatures():
            if selected_feature_ids is not None and feature.id() not in selected_feature_ids:
                continue
            qgs_geometry = feature.geometry()
            if qgs_geometry.isNull() or qgs_geometry.isEmpty():
                continue
            qgs_geometry.transform(transform)
            geometries.append(shapely.from_wkb(bytes(qgs_geometry.asWkb())))
            names.append(_attribute_text(feature, field))
        if not geometries:
            if selected_feature_ids is not None:
                raise ValueError("The selected polygon features contain no usable area.")
            raise ValueError(f"The AOI layer contains no {kind[:-1]} geometry.")
        if show:
            self.iface.setActiveLayer(layer)
            self.iface.zoomToActiveLayer()
        return kind, list(zip(unique_names(names, kind[:-1]), geometries))

    def _get_aoi_geometry(self, settings, show=True):
        """The AOI in EPSG:4326 as a shapely geometry: the polygon union, or the points of tab 1."""
        import shapely

        kind, features = self._aoi_features(settings, show)
        if kind == "points":
            return shapely.union_all([geometry for _, geometry in features])
        return union_polygon_features(list(enumerate(geometry for _, geometry in features)))

    def _with_grid_points(self, settings):
        """Tab 2 settings with "points" filled for the point grid modes (coordinates, centroids)."""
        from .aoi_selection import centroid_records, point_records

        mode = settings["grid_mode"]
        if mode not in POINT_MODES:
            return settings
        kind, features = self._aoi_features(settings, show=False)
        if mode == "points":
            if kind != "points":
                raise ValueError("'Coordinate of interest' needs 'Load a point of interest' in tab 1.")
            return dict(settings, points=point_records(features))
        if kind != "polygons":
            raise ValueError("'Centroid of polygons' needs a polygon area of interest in tab 1.")
        return dict(settings, points=centroid_records(features))


def _attribute_text(feature, field):
    """The naming attribute of a feature as text, or None when there is none or it is NULL."""
    if field is None:
        return None
    value = feature[field]
    if value is None or (hasattr(value, "isNull") and value.isNull()):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)
