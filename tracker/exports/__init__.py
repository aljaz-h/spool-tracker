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


# --- big exports are built in the background -------------------------------

import os  # noqa: E402
import uuid  # noqa: E402
from datetime import timedelta  # noqa: E402

from django.conf import settings  # noqa: E402
from django.utils import timezone  # noqa: E402

INLINE_LIMIT = 5000  # plays plus list rows; above this a download is built by a worker
KEEP_DAYS = 7
EXPORT_DIR = os.path.join(settings.MEDIA_ROOT, "exports")


def is_large(profile):
    from tracker.models import WatchEvent, WatchListItem

    rows = WatchEvent.objects.filter(profile=profile).count()
    rows += WatchListItem.objects.filter(watchlist__profile=profile).count()
    return rows > INLINE_LIMIT


def build_to_file(profile, fmt):
    """Builds the ZIP into EXPORT_DIR. Returns (file_name, summary, result)."""
    os.makedirs(EXPORT_DIR, exist_ok=True)
    name = f"{uuid.uuid4().hex}.zip"
    path = os.path.join(EXPORT_DIR, name)
    data = ProfileData(profile)
    try:
        with open(path, "wb") as handle, open_zip(handle) as zf:
            result = BUILDERS[fmt](data, Writer(zf))
    except BaseException:
        if os.path.exists(path):
            os.remove(path)  # no half-written file of someone's history left behind
        raise
    return name, summary(fmt, data.totals(), result), result


def job_path(job):
    """The file of a ready job, or None (not ready, expired, or the name is not a plain file name)."""
    if job.status != job.Status.READY or not job.file_name or os.path.basename(job.file_name) != job.file_name:
        return None
    path = os.path.join(EXPORT_DIR, job.file_name)
    return path if os.path.isfile(path) else None


def is_expired(job):
    return bool(job.finished_at) and job.finished_at < timezone.now() - timedelta(days=KEEP_DAYS)


def prune_expired():
    """Deletes the files of jobs older than KEEP_DAYS and marks them gone."""
    from tracker.models import ExportJob

    removed = 0
    cutoff = timezone.now() - timedelta(days=KEEP_DAYS)
    for job in ExportJob.objects.filter(status=ExportJob.Status.READY, finished_at__lt=cutoff):
        if job.file_name and os.path.basename(job.file_name) == job.file_name:
            try:
                os.remove(os.path.join(EXPORT_DIR, job.file_name))
            except FileNotFoundError:
                pass
        job.file_name = ""
        job.status = ExportJob.Status.FAILED
        job.error = "Expired"
        job.save(update_fields=["file_name", "status", "error"])
        removed += 1
    removed += _sweep_orphans(cutoff)
    return removed


def _sweep_orphans(cutoff):
    """Removes ZIPs in EXPORT_DIR that no job points at any more (a deleted
    profile, a crashed build) once they are older than the keep time."""
    from tracker.models import ExportJob

    if not os.path.isdir(EXPORT_DIR):
        return 0
    known = set(ExportJob.objects.exclude(file_name="").values_list("file_name", flat=True))
    removed = 0
    for name in os.listdir(EXPORT_DIR):
        path = os.path.join(EXPORT_DIR, name)
        if name in known or not os.path.isfile(path):
            continue
        if os.path.getmtime(path) < cutoff.timestamp():
            os.remove(path)
            removed += 1
    return removed


def remove_job_file(job):
    if job.file_name and os.path.basename(job.file_name) == job.file_name:
        try:
            os.remove(os.path.join(EXPORT_DIR, job.file_name))
        except FileNotFoundError:
            pass


def left_out_text(result_summary):
    """A short "what was left out" for a notification."""
    names = [i["label"].lower() for i in result_summary["items"] if i["status"] == "no"]
    return ("Left out: " + ", ".join(names) + ".") if names else "Nothing left out."
