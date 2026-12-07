"""Build the QGIS plugin ZIP.

    python scripts/build_zip.py            # dist/Weather_Extractor-<version>.zip

The QGIS plugin repository does not accept compiled files, so the ZIP holds none: the pinned
dependencies of the NOAA AORC data source (weather_extractor/requirements.txt) are installed
with pip on first use (weather_extractor/dependencies.py).
"""

from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "weather_extractor"
# Copied from the repository root into the plugin folder of the ZIP.
ROOT_FILES = ["README.md", "LICENSE"]
SKIPPED = {"__pycache__"}
COMPILED = {".pyd", ".dll", ".so", ".dylib", ".exe", ".pyc"}


def version():
    for line in (PACKAGE / "metadata.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("version="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("metadata.txt has no version.")


def build_zip():
    target = ROOT / "dist" / f"Weather_Extractor-{version()}.zip"
    target.parent.mkdir(exist_ok=True)
    count = 0
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(PACKAGE.rglob("*")):
            relative = path.relative_to(ROOT)
            parts = relative.parts
            hidden = any(part.startswith(".") for part in parts)
            if path.is_dir() or hidden or SKIPPED & set(parts) or path.suffix == ".pyc":
                continue
            if path.suffix.lower() in COMPILED:
                raise SystemExit(f"Compiled file in the plugin: {relative}")
            archive.write(path, relative.as_posix())
            count += 1
        for name in ROOT_FILES:
            archive.write(ROOT / name, f"{PACKAGE.name}/{name}")
            count += 1
    print(f"{target.relative_to(ROOT)}: {count} files, {target.stat().st_size / 1e6:.2f} MB")


if __name__ == "__main__":
    build_zip()
