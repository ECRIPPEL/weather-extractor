"""Version and citation of Weather Extractor, written in the README of every run."""

from configparser import ConfigParser
from functools import lru_cache
from pathlib import Path

# The Zenodo DOI is filled in once the record is published.
CITATION = "Rippel, E., Kavoo, T. (2026). Weather Extractor: a QGIS plugin for hydroclimatic data retrieval. Zenodo doi XXXXXXX"
# Decimals of the longitudes and latitudes written to the output files (about 1 m), as the agencies publish them.
COORDINATE_DECIMALS = 5


@lru_cache(maxsize=1)
def version():
    """The version in metadata.txt."""
    metadata = ConfigParser(interpolation=None)
    metadata.read(Path(__file__).with_name("metadata.txt"), encoding="utf-8")
    return metadata.get("general", "version", fallback="")


def retrieved_with():
    """End of the first README line: 'retrieved with Weather Extractor <version>'."""
    return f"retrieved with Weather Extractor {version()}".strip()


def citation_line():
    return f"Cite as: {CITATION}"
