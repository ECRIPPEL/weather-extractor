"""Offline tests, run with the Python of QGIS (see README, Tests).

The NOAA AORC tests need xarray and zarr. They are read from tests/libraries (not kept in git),
so the tests never install anything into the QGIS profile.
"""

from pathlib import Path
import sys

LIBRARIES = Path(__file__).resolve().parent / "libraries"
if LIBRARIES.is_dir() and str(LIBRARIES) not in sys.path:
    sys.path.append(str(LIBRARIES))
