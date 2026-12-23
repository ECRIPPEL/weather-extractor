"""Download of one public daily file, for the datasets read one file per day (TAMSAT, ARC2, RFE2)."""

from http.client import HTTPException
import time
from urllib.error import HTTPError

ATTEMPTS = 4
TIMEOUT_SECONDS = 60
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


def fetch(url, opener, attempts=ATTEMPTS, sleep=time.sleep):
    """The bytes of ``url``, or None when the archive has no such file (HTTP 404).

    A run reads thousands of files, so a network failure is tried again (after 2, 4, and 8 s)
    before it stops the run. ``opener`` is urllib's urlopen.
    """
    for attempt in range(1, attempts + 1):
        try:
            with opener(url, timeout=TIMEOUT_SECONDS) as response:
                return response.read()
        except HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code not in RETRY_STATUS or attempt == attempts:
                raise
        except (OSError, HTTPException):  # connection refused, dropped, timed out, or cut short
            if attempt == attempts:
                raise
        sleep(2 ** attempt)
