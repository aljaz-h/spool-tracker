"""Exports in other services' layouts (SPL-55): Trakt's ZIP, Letterboxd's
import files and IMDb's CSVs. build() runs a format's builder, with a zip to
write or without one to only count (the preview); the numbers come from the
same code either way."""

import tempfile

from . import imdb, letterboxd, trakt
from .common import Writer, open_zip
from .kinds import FORMAT_LABELS, FORMATS, KIND_LABELS, ProfileData, summary  # noqa: F401

BUILDERS = {"trakt": trakt.build, "letterboxd": letterboxd.build, "imdb": imdb.build}
BLURBS = {
    "trakt": "Everything: history, rewatches, ratings, watchlist and lists.",
    "letterboxd": "Movies only. TV and anime series are left out.",
    "imdb": "Rated titles, your watchlist and lists. IMDb's format has no watch dates.",
}
FILE_STEMS = {"trakt": "spool-trakt-export", "letterboxd": "spool-letterboxd-export", "imdb": "spool-imdb-export"}


def preview(profile, fmt):
    """(summary, result, data) for a profile and format, nothing written."""
    data = ProfileData(profile)
    result = BUILDERS[fmt](data, Writer())
    return summary(fmt, data.totals(), result), result, data


def build_zip(profile, fmt):
    """(file, summary, result): the export as an open temporary ZIP (closed
    and deleted when the caller closes it), and its summary."""
    data = ProfileData(profile)
    handle = tempfile.TemporaryFile(suffix=".zip")
    with open_zip(handle) as zf:
        result = BUILDERS[fmt](data, Writer(zf))
    handle.seek(0)
    return handle, summary(fmt, data.totals(), result), result
