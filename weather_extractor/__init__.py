from .dependencies import add_to_path

# NOAA AORC support dependencies, installed on first use.
add_to_path()


def classFactory(iface):
    from .plugin import WeatherExtractorPlugin

    return WeatherExtractorPlugin(iface)
