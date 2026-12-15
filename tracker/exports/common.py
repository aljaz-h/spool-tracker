"""Pieces every export builder shares: CSV-safe text, what counts as a movie,
the ids a title carries, file names, and the Writer that both writes an
export and (without a zip) only counts it, so the preview and the download
come out of the very same code."""

import csv
import io
import json
import re
import zipfile
from datetime import timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.utils import timezone

from tracker.models import MediaType

_FORMULA_TRIGGERS = ("=", "+", "-", "@")


def csv_safe(value):
    """A spreadsheet reads a cell that starts with = + - @ as a formula, and a
    title can arrive from any import: prefix such text so it stays text."""
    text = str(value)
    stripped = text.lstrip()
    if stripped and stripped[0] in _FORMULA_TRIGGERS:
        return "'" + text
    return value


def is_movie(title):
    """A film, anime films included (anime keeps media_type=anime but its
    TMDB kind says movie)."""
    return title.media_type == MediaType.MOVIE or (title.external_ids or {}).get("tmdb_kind") == "movie"


def external(title, key):
    value = (title.external_ids or {}).get(key)
    return str(value) if value not in (None, "") else ""


_NUMERIC_ID = re.compile(r"[0-9]{1,10}")
_IMDB_ID = re.compile(r"tt[0-9]{7,10}")


def numeric_id(title, key):
    """A numeric id as plain ASCII digits, or "" - str.isdigit() also accepts
    digits such as a superscript two, which int() then refuses."""
    value = external(title, key)
    return value if _NUMERIC_ID.fullmatch(value) else ""


def imdb_id(title):
    value = external(title, "imdb")
    return value if _IMDB_ID.fullmatch(value) else ""


def tmdb_id(title):
    return numeric_id(title, "tmdb")


def profile_zone(profile):
    """The profile's own time zone (blank means the server's)."""
    name = getattr(profile, "timezone", "") or ""
    if name:
        try:
            return ZoneInfo(name)
        except Exception:  # an unknown zone name is not worth failing an export for
            pass
    return timezone.get_default_timezone()


def local_date(moment, zone):
    return moment.astimezone(zone).date().isoformat()


def utc_iso(moment):
    """The form Trakt writes: UTC, milliseconds, a Z."""
    moment = moment.astimezone(dt_timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def safe_filename(name, taken, extension=".csv"):
    """A file name made from free text (a list's name): no path parts, no odd
    characters, never empty, and different from every name already used."""
    base = re.sub(r"[^\w .()\-]", "", str(name), flags=re.UNICODE)
    base = re.sub(r"\s+", " ", base).strip(" .")[:80] or "list"
    candidate, number = base + extension, 2
    while candidate.lower() in taken:
        candidate = f"{base} ({number}){extension}"
        number += 1
    taken.add(candidate.lower())
    return candidate


class Writer:
    """Where a builder puts its files. With a zip it writes them; without,
    it only records how many rows each file would hold."""

    def __init__(self, zf=None):
        self.zf = zf
        self.files = {}  # name -> rows
        self.taken = set()

    def json(self, name, data):
        self.taken.add(name.lower())
        self.files[name] = len(data)
        if self.zf is not None:
            self.zf.writestr(name, json.dumps(data, indent=2, ensure_ascii=False))

    def csv(self, name, header, rows):
        self.taken.add(name.lower())
        self.files[name] = len(rows)
        if self.zf is not None:
            buffer = io.StringIO(newline="")
            writer = csv.writer(buffer)
            writer.writerow(header)
            writer.writerows(rows)
            self.zf.writestr(name, buffer.getvalue())

    def unique_csv_name(self, name):
        return safe_filename(name, self.taken)


class Result:
    """What a build did, per kind of data: how many it wrote and how many it
    had to skip for lack of an id."""

    def __init__(self, writer):
        self.writer = writer
        self.exported = {}
        self.missing_ids = {}
        self.extra = {}

    def add(self, kind, count=1):
        self.exported[kind] = self.exported.get(kind, 0) + count

    def miss(self, kind, count=1):
        self.missing_ids[kind] = self.missing_ids.get(kind, 0) + count


def open_zip(file):
    return zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED)
