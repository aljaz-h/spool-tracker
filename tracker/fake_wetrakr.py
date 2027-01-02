"""A fake WeTrakr API, for tests and for a test stack (manage.py fake_wetrakr).

Spool must never talk to the real WeTrakr while it is being built or tested.
This answers the requests Spool makes from memory, with the request and
response shapes and the limits of WeTrakr's public docs (API 1.0.12):

- Sign-in: POST /oauth/device/code (at most 5 new codes per 15 minutes per
  caller, 429 beyond), POST /oauth/device/token (400 pending, 404 unknown,
  409 used, 410 expired, 418 denied, 429 polled faster than interval),
  POST /oauth/token (code + PKCE) and POST /oauth/token/refresh (the
  refresh token rotates; the old one keeps working for a minute, then 401
  for good).
- Limits on every call with a user token: the user's daily quota
  (QUOTA_EXCEEDED), the app's daily quota (APP_QUOTA_EXCEEDED; a develop
  key has 2,000 for the whole app), the per-user app quota
  (APP_USER_QUOTA_EXCEEDED), and at most 2 writes in flight per user
  (CONCURRENCY_LIMIT with Retry-After: 1), and per minute 200 reads and 60
  writes (a 429 with only a message). Every answer carries the X-Quota-*,
  X-App-Quota-*, X-App-User-Quota-* and RateLimit-* headers.
- Watch history (SPL-64): plays seeded with add_movie_play/add_episode_play
  (delete_play removes one), served by GET /sync/last_activities, GET
  /sync/journal (5 s hold-back, 30-day window, JOURNAL_EXPIRED) and GET
  /sync/tracking/watched/history/{movies|episodes} (normal pages of 100,
  compact pages of 5,000 walked with `after`, from_date, watched_from/to).
- Ratings, the planning list and lists (SPL-65): add_rating, add_planning,
  add_list (locked=True answers 420 on its items, like a list over the free
  plan's quota), served by GET /sync/ratings/{target}, /sync/ratings/counters,
  /sync/tracking/planning/{target}, /sync/lists and /sync/lists/{id}/items.

Written from the documented shapes only; nothing of WeTrakr's own code is in
here. `now` can be moved by tests (fake.clock)."""

import json
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest import mock
from urllib.parse import parse_qs, urlparse

import requests

WRITE_METHODS = {"POST", "PUT", "DELETE"}
DEVICE_CODES_PER_WINDOW = 5
DEVICE_CODE_WINDOW = 15 * 60
REFRESH_GRACE = 60
MINUTE_LIMITS = {"read": 200, "write": 60}
JOURNAL_HOLD_BACK = 5
JOURNAL_RETENTION_DAYS = 30


def _iso(seconds):
    moment = datetime.fromtimestamp(seconds, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _seconds(value):
    """An ISO date or a Unix timestamp -> seconds, or None."""
    if value in (None, ""):
        return None
    try:
        return float(value)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class FakeWeTrakr:
    def __init__(self, client_id="fake-client-id", user_quota=1000, app_quota=2000, app_user_quota=5000,
                 max_writes=2, device_expires_in=600, device_interval=5):
        self.client_id = client_id
        self.user_quota, self.app_quota, self.app_user_quota = user_quota, app_quota, app_user_quota
        self.max_writes = max_writes
        self.device_expires_in, self.device_interval = device_expires_in, device_interval
        self.clock = time.time
        self.lock = threading.Lock()
        self.access_tokens = {}  # token -> user
        self.refresh_tokens = {}  # token -> {"user", "retired_at"}
        self.devices = {}  # device_code -> {...}
        self.device_code_times = []
        self.used_today = {}  # user -> requests
        self.app_used_today = 0
        self.writes_in_flight = {}  # user -> count
        self.write_delay = 0.0  # seconds a write takes (to test overlap on a real server)
        self.calls = []  # (method, path)
        self.routes = {}  # (method, path) -> handler(fake, user, query, body) -> (status, body[, headers])
        self.minute_limits = dict(MINUTE_LIMITS)
        self.minute_hits = {}  # (user, "read"|"write") -> (window start, count)
        self.plays = {}  # user -> [play]
        self.journal = {}  # user -> [entry]
        self.activities = {}  # user -> {"movies": {...}, "episodes": {...}}
        self._next_id = 1000
        self._builtin = {
            ("GET", "/sync/last_activities"): FakeWeTrakr._last_activities,
            ("GET", "/sync/journal"): FakeWeTrakr._journal_page,
            ("GET", "/sync/tracking/watched/history/{target}"): FakeWeTrakr._history,
            ("GET", "/plan-usage"): lambda fake, user, query, body: (200, {"plan": fake.plans.get(user, "free")}),
            ("GET", "/sync/ratings/counters"): FakeWeTrakr._rating_counters,
            ("GET", "/sync/ratings/{target}"): FakeWeTrakr._ratings_page,
            ("GET", "/sync/tracking/planning/{target}"): FakeWeTrakr._planning_page,
            ("GET", "/sync/lists"): FakeWeTrakr._lists,
            ("GET", "/sync/lists/{id}/items"): FakeWeTrakr._list_items,
            ("POST", "/sync/tracking"): FakeWeTrakr._post_tracking,
            # SPL-67: the playing list (Continue watching) and scrobbling.
            ("GET", "/sync/tracking/playing/{target}"): FakeWeTrakr._playing_page,
            ("POST", "/scrobble/start"): lambda fake, user, query, body: fake._scrobble(user, "start", query, body),
            ("POST", "/scrobble/pause"): lambda fake, user, query, body: fake._scrobble(user, "pause", query, body),
            ("POST", "/scrobble/stop"): lambda fake, user, query, body: fake._scrobble(user, "stop", query, body),
        }
        # SPL-66: the show status lists. hold is the list's new name; paused
        # still works and is what the answers say.
        for name in ("watching", "hold", "paused", "dropped"):
            self._builtin[("GET", f"/sync/tracking/{name}/{{target}}")] = (
                lambda fake, user, query, body, name=name: fake._status_page(user, query, name)
            )
        self.show_status = {}  # user -> {show_id: {"status", "tracked_at"}}
        self.known_shows = {}  # show_id -> media
        self.tracking_posts = []  # (user, body) of every POST /sync/tracking
        self.ratings = {}  # user -> [rating]
        self.planning = {}  # user -> [media]
        self.lists = {}  # user -> [{"id", "name", "locked", "items", "changed_at"}]
        self.plans = {}  # user -> "free" | "vip"
        self.playback = {}  # user -> {key: {...}}: the playing list (SPL-67)
        self.movie_tmdb = {}  # WeTrakr movie id -> tmdb id, so a key is the same whichever id is sent
        self.scrobbles = []  # (user, action, query, body) of every scrobble call
        # WeTrakr logs a scrobbled play at its own clock, a little away from
        # the moment Spool counts the watch.
        self.scrobble_skew = 7
        # SPL-69: the public catalog (app key only): titles with their
        # community score, and switches for a slow or down WeTrakr.
        self.catalog = {}  # (kind, id) -> media
        self.catalog_delay = 0.0
        self.catalog_down = False
        self.catalog_calls = []  # (path, query, headers) of every catalog read

    # ---- seeding ----------------------------------------------------------

    def add_catalog_title(self, kind="movie", title_id=None, title="A Title", tmdb=None, imdb=None,
                          community=None, votes=0, rating=None):
        """A title in the public catalog. community/votes: ratings.wetrakr
        (under audience, as Model objects has it); rating: the plain field,
        the average of several sources, which Spool must not show."""
        title_id = title_id or self._new_id()
        media = {"id": title_id, "type": kind, "title": title, "ids": {"tmdb": tmdb, "imdb": imdb},
                 "rating": rating if rating is not None else 6.1, "rating_votes": 99999,
                 "ratings": {"imdb": {"rating": 7.0, "votes": 5000}}}
        if community is not None:
            media["ratings"]["wetrakr"] = {"audience": {"rating": community, "votes": votes, "base": 10,
                                                        "normalized_rating": community}}
        self.catalog[(kind, title_id)] = media
        return title_id

    def _catalog(self, path, query, headers):
        with self.lock:
            self.catalog_calls.append((path, dict(query), dict(headers)))
            if self.app_used_today >= self.app_quota:
                return 429, {"error": "APP_QUOTA_EXCEEDED", "message": "This app has a development key, which allows 2000 API requests per day across all its users."}, {}
            self.app_used_today += 1
        if self.catalog_delay:
            time.sleep(self.catalog_delay)
        if self.catalog_down:
            return 503, {"error": "UNAVAILABLE"}, {}
        parts = path.strip("/").split("/")
        if parts[:2] == ["media", "external"] and len(parts) == 4:
            source, value = parts[2], parts[3]
            if source not in ("tmdb", "imdb", "tvdb", "letterboxd"):
                return 400, {"error": "INVALID_PARAMETER"}, {}
            hits = [m for (kind, _), m in self.catalog.items()
                    if str(m["ids"].get(source)) == value and query.get("type") in (None, kind)]
            if not hits:
                return 404, {"error": "NOT_FOUND"}, {}
            if len(hits) > 1:
                return 409, {"error": "AMBIGUOUS"}, {}
            return 200, hits[0], {}
        if len(parts) == 2 and parts[0] in ("movies", "shows") and parts[1].isdigit():
            # Like WeTrakr, the path does not check the type.
            for (kind, title_id), media in self.catalog.items():
                if str(title_id) == parts[1]:
                    return 200, media, {}
            return 404, {"error": "NOT_FOUND"}, {}
        return 404, {"error": "NOT_FOUND"}, {}

    def _new_id(self):
        self._next_id += 1
        return self._next_id

    def _touch(self, user, target, field, at):
        section = self.activities.setdefault(user, {}).setdefault(target, {})
        section[field] = _iso(at)
        section["all"] = max(v for k, v in section.items() if k != "all")

    def _log(self, user, play, status, at):
        entry = {
            "entry_id": f"e{self._new_id()}", "category": "watched", "status": status, "action_at": _iso(at),
            "type": play["kind"], "id": play["title_id"] if play["kind"] == "movie" else play["episode_id"],
            "title": play["title"] if play["kind"] == "movie" else play["episode_title"],
            "ids": play["ids"] if play["kind"] == "movie" else play["episode_ids"], "play_id": play["play_id"],
        }
        if play["kind"] == "episode":
            entry.update(media_id=play["show_id"], season_id=play["season_id"],
                         season_number=play["season_number"], number=play["number"])
        if status != "removed":
            entry["watched_at"] = play["watched_at"]
        self.journal.setdefault(user, []).append(entry)

    def add_movie_play(self, user="tester", movie_id=None, title="A Movie", tmdb=None, release_date="2020-05-01",
                       watched_at=None, imdb=None):
        """One movie play, as if watched on WeTrakr now. Returns its play_id."""
        now = self.clock()
        ids = {k: v for k, v in (("tmdb", tmdb), ("imdb", imdb)) if v}
        play = {
            "play_id": f"p{self._new_id()}", "kind": "movie", "title_id": movie_id or self._new_id(), "title": title,
            "ids": ids, "release_date": release_date, "watched_at": watched_at or _iso(now), "changed_at": now,
        }
        self.plays.setdefault(user, []).append(play)
        if tmdb:
            self.movie_tmdb[play["title_id"]] = tmdb
        self._touch(user, "movies", "last_tracking_watched_at", now)
        self._log(user, play, "added", now)
        self._end_playback(user, self._movie_key(play["title_id"], tmdb), now)
        return play["play_id"]

    def add_episode_play(self, user="tester", show_id=None, show_title="A Show", tmdb=None, season=1, number=1,
                         episode_title="", watched_at=None, first_air_date="2019-01-01"):
        """One episode play, as if watched on WeTrakr now. Returns its play_id."""
        now = self.clock()
        show_id = show_id or self._new_id()
        play = {
            "play_id": f"p{self._new_id()}", "kind": "episode", "show_id": show_id, "title": show_title,
            "title_id": show_id, "ids": {"tmdb": tmdb} if tmdb else {}, "first_air_date": first_air_date,
            "season_id": show_id * 100 + season, "season_number": season, "number": number,
            "episode_id": show_id * 10000 + season * 100 + number, "episode_title": episode_title,
            "episode_ids": {}, "watched_at": watched_at or _iso(now), "changed_at": now,
        }
        self.plays.setdefault(user, []).append(play)
        self._touch(user, "episodes", "last_tracking_watched_at", now)
        self._log(user, play, "added", now)
        self.known_shows.setdefault(show_id, self._media("show", show_id, show_title, tmdb, first_air_date))
        # A watched episode puts its show in watching, also from hold, dropped or planning.
        self._set_status(user, show_id, "watching", now)
        self._end_playback(user, ("episode", show_id, season, number), now)
        return play["play_id"]

    # ---- playback: the playing list, paused writes and scrobbles (SPL-67) ----

    def _movie_key(self, movie_id, tmdb=None):
        tmdb = tmdb or self.movie_tmdb.get(movie_id)
        return ("movie", f"tmdb{tmdb}" if tmdb else f"id{movie_id}")

    def set_playback(self, user="tester", kind="movie", title_id=None, title="A Title", tmdb=None, season=None,
                     number=None, progress=40, runtime=6000, status="paused", at=None):
        """A title left halfway on WeTrakr (paused) or playing now. For an
        episode, title_id/title/tmdb are the show's. Returns its key."""
        now = self.clock() if at is None else at
        title_id = title_id or self._new_id()
        if kind == "movie":
            if tmdb:
                self.movie_tmdb[title_id] = tmdb
            key = self._movie_key(title_id, tmdb)
        else:
            self.known_shows.setdefault(title_id, self._media("show", title_id, title, tmdb))
            key = ("episode", title_id, season, number)
        self.playback.setdefault(user, {})[key] = {
            "kind": kind, "title_id": title_id, "title": title, "tmdb": tmdb, "season": season, "number": number,
            "status": status, "progress": progress, "runtime": runtime, "tracked_at": now, "min": 80,
        }
        self._touch(user, "movies" if kind == "movie" else "episodes", "last_playback_at", now)
        return key

    def playback_of(self, user, key):
        return self.playback.get(user, {}).get(key)

    def _end_playback(self, user, key, now):
        if self.playback.get(user, {}).pop(key, None) is not None:
            self._touch(user, "movies" if key[0] == "movie" else "episodes", "last_playback_at", now)

    def _has_play(self, user, key):
        for play in self.plays.get(user, []):
            if play["kind"] == "movie" and key[0] == "movie":
                if self._movie_key(play["title_id"], (play["ids"] or {}).get("tmdb")) == key:
                    return True
            elif play["kind"] == "episode" and key == ("episode", play["show_id"], play["season_number"],
                                                        play["number"]):
                return True
        return False

    def _playing_page(self, user, query, body):
        kind = {"movies": "movie", "episodes": "episode"}.get(query.get("target"))
        if kind is None:
            return 400, {"error": "INVALID_TARGET"}
        rows = []
        for row in self.playback.get(user, {}).values():
            if row["kind"] != kind:
                continue
            block = {"status": row["status"], "progress_percent": int(row["progress"]),
                     "runtime_seconds": row["runtime"], "tracked_at": _iso(row["tracked_at"])}
            if kind == "movie":
                obj = {**self._media("movie", row["title_id"], row["title"], row["tmdb"]), "playback": block}
            else:
                show = self.known_shows.get(row["title_id"]) or self._media("show", row["title_id"], row["title"])
                obj = {"type": "episode", "id": row["title_id"] * 10000 + row["season"] * 100 + row["number"],
                       "season_number": row["season"], "number": row["number"],
                       "show": {"id": show["id"], "title": show["title"], "ids": show["ids"]}, "playback": block}
            rows.append({"obj": obj, "changed_at": row["tracked_at"]})
        chunk, headers = self._paged(rows, query)
        return 200, [r["obj"] for r in chunk], headers

    def _paused_write(self, user, key, describe, item, now):
        """A paused write (POST /sync/tracking, status paused): "added",
        "existing" or the errored message - WeTrakr's documented rules."""
        try:
            progress = float(item.get("progress"))
        except (TypeError, ValueError):
            return "progress is required"
        if not 0 < progress < 100:
            return "progress must be greater than 0 and lower than 100"
        at = _seconds(item["paused_at"]) if item.get("paused_at") else now
        if at is None or at > now + 1:
            return "paused_at is in the future"
        if self._has_play(user, key):
            return "Already watched!"
        current = self.playback.get(user, {}).get(key)
        if current is not None and current["status"] == "playing":
            return "A playback session is in progress"
        if current is not None and at <= current["tracked_at"]:
            return "existing"
        self.playback.setdefault(user, {})[key] = {
            **describe, "status": "paused", "progress": progress,
            "runtime": (current or {}).get("runtime") or describe.get("runtime"), "tracked_at": at, "min": 80,
        }
        self._touch(user, "movies" if key[0] == "movie" else "episodes", "last_playback_at", now)
        return "added"

    def _scrobble_target(self, body):
        """(key, describe) for a scrobble body, or an (status, error) answer."""
        movie, show, episode = body.get("movie"), body.get("show"), body.get("episode")
        if (movie and show) or not (movie or (show and episode)) or body.get("progress") is None:
            return None, (400, {"error": "INVALID_BODY"})
        if movie:
            tmdb = (movie.get("ids") or {}).get("tmdb")
            if movie.get("id") is None and not tmdb:
                return None, (404, {"error": "NOT_FOUND"})
            movie_id = movie.get("id") or next(
                (mid for mid, t in self.movie_tmdb.items() if str(t) == str(tmdb)), None) or self._new_id()
            if tmdb:
                self.movie_tmdb[movie_id] = tmdb
            return (self._movie_key(movie_id, tmdb),
                    {"kind": "movie", "title_id": movie_id, "title": movie.get("title") or f"Movie {movie_id}",
                     "tmdb": tmdb or self.movie_tmdb.get(movie_id), "season": None, "number": None}), None
        show_id = self._find_show(show)
        if show_id is None or episode.get("season") is None or episode.get("number") is None:
            return None, (404, {"error": "NOT_FOUND"})
        media = self.known_shows[show_id]
        return (("episode", show_id, int(episode["season"]), int(episode["number"])),
                {"kind": "episode", "title_id": show_id, "title": media["title"], "tmdb": media["ids"].get("tmdb"),
                 "season": int(episode["season"]), "number": int(episode["number"])}), None

    def _log_scrobbled_play(self, user, key, describe, now):
        """A finished scrobble logs one play, at WeTrakr's own clock - none
        when the title has a play from the last 24 hours (WeTrakr's rule)."""
        for play in self.plays.get(user, []):
            same = (self._movie_key(play["title_id"], (play["ids"] or {}).get("tmdb")) == key
                    if play["kind"] == "movie" else
                    key == ("episode", play["show_id"], play["season_number"], play["number"]))
            if same and now - (_seconds(play["watched_at"]) or 0) < 86400:
                self._end_playback(user, key, now)
                return None
        when = _iso(now + self.scrobble_skew)
        if key[0] == "movie":
            return self.add_movie_play(user, movie_id=describe["title_id"], title=describe["title"],
                                       tmdb=describe["tmdb"], watched_at=when)
        return self.add_episode_play(user, show_id=describe["title_id"], show_title=describe["title"],
                                     tmdb=describe["tmdb"], season=describe["season"], number=describe["number"],
                                     watched_at=when)

    def _scrobble(self, user, action, query, body):
        self.scrobbles.append((user, action, dict(query), body))
        now = self.clock()
        target, problem = self._scrobble_target(body)
        if problem:
            return problem
        key, describe = target
        progress = max(0.0, min(100.0, float(body["progress"])))
        threshold = int(query.get("min_progress") or 80)
        rows = self.playback.setdefault(user, {})
        if action == "start":
            # Only one title plays at a time: another one playing is closed.
            for other_key, row in list(rows.items()):
                if other_key != key and row["status"] == "playing":
                    if row["progress"] >= row["min"]:
                        self._log_scrobbled_play(user, other_key, row, now)
                    else:
                        row["status"] = "paused"
                        row["tracked_at"] = now
            current = rows.get(key) or {}
            rows[key] = {**describe, "status": "playing", "progress": progress,
                         "runtime": current.get("runtime") or 6000, "tracked_at": now, "min": threshold}
            self._touch(user, "movies" if key[0] == "movie" else "episodes", "last_playback_at", now)
            return 201, {"action": "start", "progress": progress, "media": describe}
        if action == "pause":
            current = rows.get(key) or {}
            rows[key] = {**describe, "status": "paused", "progress": progress,
                         "runtime": current.get("runtime") or 6000, "tracked_at": now,
                         "min": current.get("min", threshold)}
            self._touch(user, "movies" if key[0] == "movie" else "episodes", "last_playback_at", now)
            return 200, {"action": "pause", "progress": progress}
        if progress >= threshold:
            self._log_scrobbled_play(user, key, describe, now)
            self._end_playback(user, key, now)
            return 201, {"action": "scrobble", "progress": progress}
        current = rows.get(key) or {}
        rows[key] = {**describe, "status": "paused", "progress": progress,
                     "runtime": current.get("runtime") or 6000, "tracked_at": now, "min": threshold}
        self._touch(user, "movies" if key[0] == "movie" else "episodes", "last_playback_at", now)
        return 200, {"action": "pause", "progress": progress}

    def run_out_sessions(self, user="tester"):
        """What WeTrakr's clock does to a session nobody stopped once its
        runtime is up: it is closed as watched."""
        now = self.clock()
        for key, row in list(self.playback.get(user, {}).items()):
            if row["status"] == "playing":
                self._log_scrobbled_play(user, key, row, now)

    # ---- show statuses (SPL-66) ---------------------------------------------

    def set_show_status(self, user="tester", show_id=None, title="A Show", tmdb=None, status="hold"):
        """A status given on WeTrakr (watching, hold, dropped, planning, or
        None to clear it). Returns the show id."""
        show_id = show_id or self._new_id()
        self.known_shows.setdefault(show_id, self._media("show", show_id, title, tmdb))
        self._set_status(user, show_id, status, self.clock())
        return show_id

    def status_of(self, user, show_id):
        return (self.show_status.get(user, {}).get(show_id) or {}).get("status")

    def _set_status(self, user, show_id, status, now):
        status = "hold" if status == "paused" else status
        rows = self.show_status.setdefault(user, {})
        old = (rows.get(show_id) or {}).get("status")
        if old == status:
            return False
        if status:
            rows[show_id] = {"status": status, "tracked_at": now}
        else:
            rows.pop(show_id, None)
        if old:
            self._touch(user, "shows", "last_tracking_removed_at", now)
        if status:
            self._touch(user, "shows", f"last_tracking_{status}_at", now)
            if status == "hold":
                self._touch(user, "shows", "last_tracking_paused_at", now)
        return True

    def _find_show(self, item):
        if item.get("id") in self.known_shows:
            return item["id"]
        tmdb = (item.get("ids") or {}).get("tmdb")
        for show_id, media in self.known_shows.items():
            if tmdb and str(media["ids"].get("tmdb")) == str(tmdb):
                return show_id
        return None

    def _status_page(self, user, query, name):
        if query.get("target") != "shows":
            return 200, [], {"X-Pagination-Page-Count": "1"}
        want = "hold" if name == "paused" else name
        rows = []
        for show_id, row in self.show_status.get(user, {}).items():
            if row["status"] == want:
                media = self.known_shows[show_id]
                # As WeTrakr's docs: the compact show only; the status row
                # (with its date) only with extended=interactions.
                obj = dict(media)
                if "interactions" in str(query.get("extended") or ""):
                    obj["interactions"] = {"user": {"tracking": {"last": {
                        "status": "paused" if want == "hold" else want, "tracked_at": _iso(row["tracked_at"])}}}}
                rows.append({"obj": obj, "changed_at": row["tracked_at"]})
        chunk, headers = self._paged(rows, query)
        return 200, [r["obj"] for r in chunk], headers

    def _post_tracking(self, user, query, body):
        """Watched movies, watched episodes nested in their show (each a play;
        a show not seen before is taken as in WeTrakr's catalog), and show
        statuses (watching, hold or paused, dropped, planning). Anything else
        comes back in errored."""
        self.tracking_posts.append((user, body))
        now = self.clock()
        added, existing, not_found, errored, plays = {}, {}, [], [], []
        not_found_episodes = []
        errored_movies = []

        def paused(key, describe, item, errored_into):
            outcome = self._paused_write(user, key, describe, item, now)
            if outcome in ("added", "existing"):
                into = added if outcome == "added" else existing
                into["paused"] = into.get("paused", 0) + 1
            else:
                errored_into.append({**item, "error": outcome})

        for item in body.get("movies") or []:
            if item.get("status") == "paused":
                ids = item.get("ids") or {}
                key = self._movie_key(item.get("id"), ids.get("tmdb"))
                describe = {"kind": "movie", "title_id": item.get("id") or self._new_id(),
                            "title": f"Movie {item.get('id') or ids.get('tmdb')}",
                            "tmdb": ids.get("tmdb") or self.movie_tmdb.get(item.get("id")), "season": None,
                            "number": None}
                paused(key, describe, item, errored_movies)
                continue
            if item.get("status") == "watched":
                ids = item.get("ids") or {}
                play_id = self.add_movie_play(user, movie_id=item.get("id"), title=f"Movie {item.get('id') or ids.get('tmdb')}",
                                              tmdb=ids.get("tmdb"), watched_at=item.get("tracked_at"))
                added["movies"] = added.get("movies", 0) + 1
                plays.append({"play_id": play_id})  # as the real answer: only the play's id (0.220.1)
        for item in body.get("shows") or []:
            status = item.get("status")
            if not status and item.get("seasons"):
                # SPL-67: episodes left halfway, each with its own status
                # (paused on the show itself would mean on hold).
                show_id = self._find_show(item)
                if show_id is None:
                    # As WeTrakr's docs: nested episodes not found come back
                    # under notFound.episodes, with their show and numbers.
                    show = {k: item[k] for k in ("id", "ids") if k in item}
                    not_found_episodes.extend({"show": show, "season": season["number"], "number": episode["number"]}
                                              for season in item["seasons"] for episode in season.get("episodes") or [])
                    continue
                media = self.known_shows[show_id]
                for season in item["seasons"]:
                    for episode in season.get("episodes") or []:
                        if episode.get("status") != "paused":
                            errored.append({**item, "error": "status is required"})
                            continue
                        describe = {"kind": "episode", "title_id": show_id, "title": media["title"],
                                    "tmdb": media["ids"].get("tmdb"), "season": season["number"],
                                    "number": episode["number"]}
                        paused(("episode", show_id, season["number"], episode["number"]), describe,
                               {**item, **episode}, errored)
                continue
            if status == "watched" and item.get("seasons"):
                show_id = self._find_show(item)
                if show_id is None:
                    show_id = item.get("id") or self._new_id()
                    tmdb = (item.get("ids") or {}).get("tmdb")
                    self.known_shows[show_id] = self._media("show", show_id, f"Show {show_id}", tmdb)
                media = self.known_shows[show_id]
                for season in item["seasons"]:
                    for episode in season.get("episodes") or []:
                        play_id = self.add_episode_play(user, show_id=show_id, show_title=media["title"],
                                                        tmdb=media["ids"].get("tmdb"), season=season["number"],
                                                        number=episode["number"], watched_at=episode.get("tracked_at"))
                        added["episodes"] = added.get("episodes", 0) + 1
                        plays.append({"play_id": play_id})
                continue
            if status not in ("watching", "hold", "paused", "dropped", "planning") or item.get("seasons"):
                errored.append({**item, "message": "not handled by the fake"})
                continue
            show_id = self._find_show(item)
            if show_id is None:
                not_found.append(item)
                continue
            key = "hold" if status == "paused" else status
            if self._set_status(user, show_id, key, now):
                added[key] = added.get(key, 0) + 1
            else:
                existing[key] = existing.get(key, 0) + 1
        if plays:
            added["plays"] = plays
        answer = {"added": added, "existing": existing, "notFound": {"shows": not_found, "episodes": not_found_episodes}}
        if errored or errored_movies:
            answer["errored"] = {"shows": errored, "movies": errored_movies}
        return 200, answer

    @staticmethod
    def _media(kind, title_id, title, tmdb=None, date=None):
        media = {"type": kind, "id": title_id, "title": title, "ids": {"tmdb": tmdb} if tmdb else {}}
        media["release_date" if kind == "movie" else "first_air_date"] = date
        return media

    def add_rating(self, user="tester", kind="movie", title_id=None, title="A Title", tmdb=None, rating=8.0,
                   season=None, date="2020-05-01"):
        """A rating given on WeTrakr: a movie, a show, or (season=n) a season
        of a show, or kind="episode" (only counted)."""
        now = self.clock()
        title_id = title_id or self._new_id()
        if kind == "season":
            obj = {"type": "season", "id": title_id * 100 + season, "number": season,
                   "show": self._media("show", title_id, title, tmdb, date)}
        else:
            obj = self._media(kind, title_id, title, tmdb, date)
        # As WeTrakr's docs: interactions.user.rating is {rating, rated_at}.
        obj["interactions"] = {"user": {"rating": {"rating": rating, "rated_at": _iso(now)}}}
        self.ratings.setdefault(user, []).append({"kind": kind, "obj": obj, "changed_at": now})
        self._touch(user, "ratings", "last_updated_at", now)
        return obj

    def add_planning(self, user="tester", kind="movie", title_id=None, title="A Title", tmdb=None, date="2020-05-01"):
        now = self.clock()
        obj = self._media(kind, title_id or self._new_id(), title, tmdb, date)
        self.planning.setdefault(user, []).append({"kind": kind, "obj": obj, "changed_at": now})
        self._touch(user, "movies" if kind == "movie" else "shows", "last_tracking_planning_at", now)
        return obj

    def add_list(self, user="tester", name="A List", items=(), locked=False, privacy="private"):
        """items: [(kind, title_id, title, tmdb)]."""
        now = self.clock()
        entry = {"id": self._new_id(), "name": name, "locked": locked, "privacy": privacy, "changed_at": now,
                 "items": [self._media(kind, tid, title, tmdb) for kind, tid, title, tmdb in items]}
        self.lists.setdefault(user, []).append(entry)
        self._touch(user, "lists", "last_updated_at", now)
        return entry

    def remove_list(self, user, list_id):
        """Deletes a list: with from_date, GET /sync/lists then names it with
        status removed (WeTrakr's docs); its items answer 404."""
        now = self.clock()
        for entry in self.lists.get(user, []):
            if entry["id"] == list_id:
                entry["removed"], entry["changed_at"] = True, now
                self._touch(user, "lists", "last_updated_at", now)

    def add_list_item(self, user, list_id, kind, title_id, title, tmdb=None):
        now = self.clock()
        for entry in self.lists.get(user, []):
            if entry["id"] == list_id:
                entry["items"].append(self._media(kind, title_id, title, tmdb))
                entry["changed_at"] = now
                self._touch(user, "lists", "last_updated_at", now)

    def _paged(self, rows, query):
        from_date = _seconds(query.get("from_date"))
        if from_date is not None:
            rows = [r for r in rows if r["changed_at"] > from_date]
        limit = min(int(query.get("limit", 20)), 100)
        page = int(query.get("page", 1))
        page_count = max(1, -(-len(rows) // limit))
        chunk = rows[(page - 1) * limit:page * limit]
        headers = {"X-Pagination-Page": str(page), "X-Pagination-Page-Count": str(page_count),
                   "X-Pagination-Item-Count": str(len(rows))}
        return chunk, headers

    def _ratings_page(self, user, query, body):
        kinds = {"movies": "movie", "shows": "show", "seasons": "season", "episodes": "episode"}
        kind = kinds.get(query.get("target"))
        if kind is None:
            return 404, {"error": "NOT_FOUND"}
        rows = [r for r in self.ratings.get(user, []) if r["kind"] == kind]
        chunk, headers = self._paged(rows, query)
        return 200, [r["obj"] for r in chunk], headers

    def _rating_counters(self, user, query, body):
        counts = {"movies": 0, "shows": 0, "seasons": 0, "episodes": 0}
        for r in self.ratings.get(user, []):
            counts[{"movie": "movies", "show": "shows", "season": "seasons", "episode": "episodes"}[r["kind"]]] += 1
        return 200, {**counts, "all": sum(counts.values())}

    def _planning_page(self, user, query, body):
        kind = {"movies": "movie", "shows": "show"}.get(query.get("target"))
        if kind is None:
            return 400, {"error": "INVALID_TARGET"}
        chunk, headers = self._paged([r for r in self.planning.get(user, []) if r["kind"] == kind], query)
        return 200, [r["obj"] for r in chunk], headers

    def _lists(self, user, query, body):
        from_date = _seconds(query.get("from_date"))
        rows = [e for e in self.lists.get(user, []) if from_date is None or e["changed_at"] > from_date]
        rows = [e for e in rows if not e.get("removed") or from_date is not None]
        return 200, [{"id": e["id"], "status": "removed"} if e.get("removed") else {"id": e["id"], "name": e["name"], "privacy": e.get("privacy", "private"), "locked": e["locked"],
                      "total_items": len(e["items"]), "items_count": len(e["items"]),
                      "permissions": {"is_owner": True, "is_collaborator": False}} for e in rows]

    def _list_items(self, user, query, body):
        for entry in self.lists.get(user, []):
            if str(entry["id"]) == str(query.get("id")) and not entry.get("removed"):
                if entry["locked"]:
                    return 420, {"error": "PLAN_LIMIT_REACHED", "reason": "lists", "upgrade_url": "https://wetrakr.com/vip"}
                chunk, headers = self._paged([{"changed_at": 0, **item} for item in entry["items"]],
                                             {k: v for k, v in query.items() if k != "from_date"})
                return 200, [{k: v for k, v in item.items() if k != "changed_at"} for item in chunk], headers
        return 404, {"error": "NOT_FOUND"}

    def delete_play(self, user, play_id):
        now = self.clock()
        for play in list(self.plays.get(user, [])):
            if play["play_id"] == play_id:
                self.plays[user].remove(play)
                target = "movies" if play["kind"] == "movie" else "episodes"
                # WeTrakr's docs: a deleted play moves both stamps.
                self._touch(user, target, "last_tracking_removed_at", now)
                self._touch(user, target, "last_tracking_watched_at", now)
                self._log(user, play, "removed", now)
                return True
        return False

    # ---- watch history routes ---------------------------------------------

    def _last_activities(self, user, query, body):
        acts = self.activities.get(user, {})
        data = {k: dict(v) for k, v in acts.items()}
        stamps = [v["all"] for v in acts.values() if v.get("all")]
        if stamps:
            data["all"] = max(stamps)
        data["journal_visible_until"] = _iso(self.clock() - JOURNAL_HOLD_BACK)
        return 200, data

    def _journal_page(self, user, query, body):
        from_date = _seconds(query.get("from_date"))
        if from_date is None:
            return 400, {"error": "INVALID_FROM_DATE"}
        now = self.clock()
        oldest = now - JOURNAL_RETENTION_DAYS * 86400
        if from_date < oldest:
            return 400, {"error": "JOURNAL_EXPIRED", "oldest": _iso(oldest)}
        visible_until = now - JOURNAL_HOLD_BACK
        categories = set(filter(None, (query.get("category") or "").split(",")))
        entries = [
            e for e in self.journal.get(user, [])
            if from_date < _seconds(e["action_at"]) <= visible_until and (not categories or e["category"] in categories)
        ]
        entries.sort(key=lambda e: (e["action_at"], e["entry_id"]))
        limit = min(int(query.get("limit", 100)), 1000)
        page = int(query.get("page", 1))
        page_count = max(1, -(-len(entries) // limit))
        chunk = entries[(page - 1) * limit:page * limit]
        headers = {"X-Pagination-Page": str(page), "X-Pagination-Page-Count": str(page_count),
                   "X-Pagination-Item-Count": str(len(entries))}
        return 200, {"retention_days": JOURNAL_RETENTION_DAYS, "visible_until": _iso(visible_until), "journal": chunk}, headers

    def _history(self, user, query, body):
        target = query.get("target")
        if target not in ("movies", "episodes"):
            return 400, {"error": "INVALID_TARGET"}
        compact = query.get("compact") == "true"
        if compact and "page" in query:
            return 400, {"error": "CURSOR_REQUIRED"}
        if not compact and "after" in query:
            return 400, {"error": "CURSOR_NEEDS_COMPACT"}
        kind = "movie" if target == "movies" else "episode"
        plays = [p for p in self.plays.get(user, []) if p["kind"] == kind]
        from_date = _seconds(query.get("from_date"))
        if query.get("from_date") and from_date is None:
            return 400, {"error": "INVALID_FROM_DATE"}
        if from_date is not None:
            plays = [p for p in plays if p["changed_at"] > from_date]
        low, high = _seconds(query.get("watched_from")), _seconds(query.get("watched_to"))
        if low is not None:
            plays = [p for p in plays if _seconds(p["watched_at"]) >= low]
        if high is not None:
            plays = [p for p in plays if _seconds(p["watched_at"]) <= high]
        plays.sort(key=lambda p: (p["watched_at"], p["play_id"]), reverse=True)
        if compact:
            limit = min(int(query.get("limit", 100)), 5000)
            start = int((query.get("after") or "c0")[1:])
            chunk = plays[start:start + limit]
            headers = {"X-Pagination-Next": f"c{start + limit}"} if start + limit < len(plays) else {}
            return 200, [self._compact_row(p) for p in chunk], headers
        limit = min(int(query.get("limit", 100)), 100)
        page = int(query.get("page", 1))
        page_count = max(1, -(-len(plays) // limit))
        chunk = plays[(page - 1) * limit:page * limit]
        headers = {"X-Pagination-Page": str(page), "X-Pagination-Page-Count": str(page_count),
                   "X-Pagination-Item-Count": str(len(plays))}
        return 200, [self._full_row(p) for p in chunk], headers

    @staticmethod
    def _full_row(play):
        if play["kind"] == "movie":
            return {"id": play["play_id"], "watched_at": play["watched_at"], "movie": {
                "id": play["title_id"], "title": play["title"], "ids": play["ids"], "release_date": play["release_date"]}}
        return {"id": play["play_id"], "watched_at": play["watched_at"], "episode": {
            "id": play["episode_id"], "title": play["episode_title"], "season_number": play["season_number"],
            "number": play["number"], "show": {"id": play["show_id"], "title": play["title"], "ids": play["ids"]}}}

    @staticmethod
    def _compact_row(play):
        if play["kind"] == "movie":
            return {"type": "movie", "id": play["title_id"], "ids": play["ids"], "play_id": play["play_id"],
                    "watched_at": play["watched_at"]}
        return {"type": "episode", "id": play["episode_id"], "ids": play["episode_ids"], "play_id": play["play_id"],
                "watched_at": play["watched_at"], "show_id": play["show_id"], "show_ids": play["ids"],
                "season_id": play["season_id"], "season_number": play["season_number"], "number": play["number"]}

    def sign_in(self, user="tester"):
        """Tokens for `user`, as if they had connected: (access, refresh)."""
        access, refresh = "at-" + secrets.token_hex(8), "rt-" + secrets.token_hex(8)
        self.access_tokens[access] = user
        self.refresh_tokens[refresh] = {"user": user, "retired_at": None}
        return access, refresh

    def approve(self, user_code, user="tester"):
        self._device_by_user_code(user_code)["answer"] = ("approved", user)

    def deny(self, user_code):
        self._device_by_user_code(user_code)["answer"] = ("denied", None)

    def expire_access(self, user=None):
        """Every access token (of `user`) stops working, like after 7 days."""
        for token, owner in list(self.access_tokens.items()):
            if user is None or owner == user:
                del self.access_tokens[token]

    def revoke(self, user="tester"):
        """The user disconnects Spool on WeTrakr: refresh tokens die too."""
        self.expire_access(user)
        for token, info in list(self.refresh_tokens.items()):
            if info["user"] == user:
                del self.refresh_tokens[token]

    def _device_by_user_code(self, user_code):
        for device in self.devices.values():
            if device["user_code"] == user_code:
                return device
        raise KeyError(user_code)

    # ---- requests ---------------------------------------------------------

    def handle(self, method, url, params=None, body=None, headers=None):
        """(status, json body, extra headers) for one request."""
        parsed = urlparse(url)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        query.update({k: str(v) for k, v in (params or {}).items()})
        body = body or {}
        headers = headers or {}
        with self.lock:
            self.calls.append((method, path))
        if headers.get("wetrakr-api-key", self.client_id) != self.client_id and path != "/oauth/device/token":
            return 401, {"error": "INVALID_API_KEY"}, {}
        if path == "/oauth/device/code":
            return self._device_code(body)
        if path == "/oauth/device/token":
            return self._device_token(body)
        if path == "/oauth/token/refresh":
            return self._refresh(body)
        if path == "/oauth/token":
            return 400, {"error": "invalid_grant", "message": "The authorization code is invalid, expired or was already used."}, {}
        token = (headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        if not token and (path.startswith("/media/external/") or path.split("/")[1:2] in (["movies"], ["shows"])):
            return self._catalog(path, query, headers)
        user = self.access_tokens.get(token)
        if user is None:
            return 401, {"error": "TOKEN_REVOKED" if token.startswith("at-") else "INVALID_TOKEN"}, {}
        limited = self._minute(user, method) or self._count(user)
        if limited:
            return limited
        handler = self.routes.get((method, path)) or self._match_route(method, path)
        if handler is None:
            handler = self._builtin.get((method, path)) or self._match_route(method, path, self._builtin)
        if handler is None:
            return 404, {"error": "NOT_FOUND"}, self._quota_headers(user)
        if method in WRITE_METHODS:
            with self.lock:
                if self.writes_in_flight.get(user, 0) >= self.max_writes:
                    return 429, {"error": "CONCURRENCY_LIMIT", "message": "Too many simultaneous write requests (limit 2 per user)."}, {"Retry-After": "1", **self._quota_headers(user)}
                self.writes_in_flight[user] = self.writes_in_flight.get(user, 0) + 1
            try:
                if self.write_delay:
                    time.sleep(self.write_delay)
                result = handler(self, user, query, body)
            finally:
                with self.lock:
                    self.writes_in_flight[user] -= 1
        else:
            result = handler(self, user, query, body)
        status, data = result[0], result[1]
        extra = result[2] if len(result) > 2 else {}
        return status, data, {**self._quota_headers(user), **extra}

    def _minute(self, user, method):
        """Per-minute window per user: 200 reads, 60 writes. Past it, a 429
        with only a message (no error code), like WeTrakr."""
        kind = "write" if method in WRITE_METHODS else "read"
        now = self.clock()
        with self.lock:
            start, count = self.minute_hits.get((user, kind), (now, 0))
            if now - start >= 60:
                start, count = now, 0
            if count >= self.minute_limits[kind]:
                self.minute_hits[(user, kind)] = (start, count)
                return 429, {"message": "Too many requests, slow down."}, {
                    "Retry-After": str(int(60 - (now - start)) + 1), **self._quota_headers(user)}
            self.minute_hits[(user, kind)] = (start, count + 1)
        return None

    def _match_route(self, method, path, routes=None):
        """Routes with {placeholders}, e.g. ("GET", "/sync/lists/{id}/items")."""
        for (m, pattern), handler in (self.routes if routes is None else routes).items():
            if m != method or "{" not in pattern:
                continue
            want, got = pattern.strip("/").split("/"), path.strip("/").split("/")
            if len(want) == len(got) and all(w.startswith("{") or w == g for w, g in zip(want, got)):
                return lambda fake, user, query, body, _h=handler, _g=got, _w=want: _h(
                    fake, user, {**query, **{w.strip("{}"): g for w, g in zip(_w, _g) if w.startswith("{")}}, body)
        return None

    def _count(self, user):
        with self.lock:
            if self.app_used_today >= self.app_quota:
                return 429, {"error": "APP_QUOTA_EXCEEDED", "message": "This app has a development key, which allows 2000 API requests per day across all its users."}, self._quota_headers(user)
            used = self.used_today.get(user, 0)
            if used >= self.app_user_quota:
                return 429, {"error": "APP_USER_QUOTA_EXCEEDED", "message": "This user has made 5000 requests today through this app."}, self._quota_headers(user)
            if used >= self.user_quota:
                return 429, {"error": "QUOTA_EXCEEDED", "message": "This user's free plan allows 1000 API requests per day.", "upgrade_url": "https://wetrakr.com/vip"}, self._quota_headers(user)
            self.used_today[user] = used + 1
            self.app_used_today += 1
        return None

    def _quota_headers(self, user):
        used = self.used_today.get(user, 0)
        now = self.clock()
        start, count = self.minute_hits.get((user, "read"), (now, 0))
        minute = {
            "RateLimit-Limit": str(self.minute_limits["read"]),
            "RateLimit-Remaining": str(max(0, self.minute_limits["read"] - count)),
            "RateLimit-Reset": str(max(0, int(60 - (now - start)))),
        }
        return {
            **minute,
            "X-Quota-Limit": str(self.user_quota),
            "X-Quota-Remaining": str(max(0, self.user_quota - used)),
            "X-Quota-Reset": "3600",
            "X-App-Quota-Limit": str(self.app_quota),
            "X-App-Quota-Remaining": str(max(0, self.app_quota - self.app_used_today)),
            "X-App-User-Quota-Limit": str(self.app_user_quota),
            "X-App-User-Quota-Remaining": str(max(0, self.app_user_quota - used)),
        }

    def _issue(self, user):
        access, refresh = self.sign_in(user)
        return {"access_token": access, "token_type": "Bearer", "expires_in": 7 * 86400,
                "refresh_token": refresh, "new_refresh_token": refresh}

    def _device_code(self, body):
        if body.get("client_id") != self.client_id:
            return 401, {"error": "INVALID_CLIENT"}, {}
        now = self.clock()
        self.device_code_times = [t for t in self.device_code_times if now - t < DEVICE_CODE_WINDOW]
        if len(self.device_code_times) >= DEVICE_CODES_PER_WINDOW:
            return 429, {"error": "TOO_MANY_REQUESTS"}, {}
        self.device_code_times.append(now)
        device_code = "dc-" + secrets.token_hex(16)
        user_code = secrets.token_hex(3).upper()
        self.devices[device_code] = {"user_code": user_code, "created": now, "last_poll": None,
                                     "answer": None, "used": False}
        return 200, {"device_code": device_code, "user_code": user_code,
                     "verification_url": "https://wetrakr.com/activate",
                     "expires_in": self.device_expires_in, "interval": self.device_interval}, {}

    def _device_token(self, body):
        code, client_id = body.get("code") or body.get("device_code"), body.get("client_id")
        if not code or not client_id:
            return 400, {"error": "invalid_request"}, {}
        device = self.devices.get(code)
        if device is None or client_id != self.client_id:
            return 404, {"error": "invalid_code"}, {}
        now = self.clock()
        if device["used"]:
            return 409, {"error": "already_used"}, {}
        if now - device["created"] >= self.device_expires_in:
            return 410, {"error": "expired_token"}, {}
        if device["last_poll"] is not None and now - device["last_poll"] < self.device_interval:
            device["last_poll"] = now
            return 429, {"error": "slow_down"}, {}
        device["last_poll"] = now
        answer = device["answer"]
        if answer is None:
            return 400, {"error": "authorization_pending"}, {}
        if answer[0] == "denied":
            return 418, {"error": "access_denied"}, {}
        device["used"] = True
        return 200, self._issue(answer[1]), {}

    def _refresh(self, body):
        token = body.get("refresh_token")
        if not token:
            return 400, {"error": "invalid_request"}, {}
        info = self.refresh_tokens.get(token)
        now = self.clock()
        if info is None or (info["retired_at"] is not None and now - info["retired_at"] > REFRESH_GRACE):
            return 401, {"error": "TOKEN_REVOKED", "message": "The refresh token is invalid, expired or was rotated."}, {}
        info["retired_at"] = info["retired_at"] or now
        return 200, self._issue(info["user"]), {}

    # ---- in tests ---------------------------------------------------------

    def response(self, method, url, params=None, json=None, headers=None, **kwargs):
        status, data, extra = self.handle(method.upper(), url, params=params, body=json, headers=headers)
        response = requests.Response()
        response.status_code = status
        response._content = (json_module.dumps(data) if data is not None else "").encode()
        response.headers.update({"Content-Type": "application/json", **extra})
        response.url = url
        response.request = requests.Request(method.upper(), url).prepare()
        return response

    @contextmanager
    def patched(self):
        """Routes integrations.wetrakr's requests to this fake."""
        target = "tracker.integrations.wetrakr.requests"
        with mock.patch(f"{target}.request", side_effect=lambda method, url, **kw: self.response(method, url, **kw)), \
                mock.patch(f"{target}.post", side_effect=lambda url, **kw: self.response("POST", url, **kw)), \
                mock.patch(f"{target}.get", side_effect=lambda url, **kw: self.response("GET", url, **kw)):
            yield self


json_module = json


def serve(fake, host="0.0.0.0", port=8298):
    """Serves a FakeWeTrakr over HTTP (manage.py fake_wetrakr)."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def _activate(self, method):
            """The fake's own approval page (WETRAKR_ACTIVATE_URL on a test
            stack): Allow or Deny a code, as the person would on wetrakr.com."""
            from html import escape
            from urllib.parse import parse_qs as _qs

            query = {k: v[0] for k, v in _qs(urlparse(self.path).query).items()}
            note = ""
            if method == "POST":
                length = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in _qs(self.rfile.read(length).decode()).items()}
                query["code"] = form.get("code", "")
                try:
                    (fake.deny if form.get("answer") == "deny" else fake.approve)(query["code"].strip().upper())
                    note = "Denied." if form.get("answer") == "deny" else "Allowed. You can go back to Spool."
                except KeyError:
                    note = "Unknown code."
            code = escape(query.get("code", ""))
            page = (f"<!doctype html><title>Fake WeTrakr</title><h1>Fake WeTrakr: allow Spool?</h1><p>{note}</p>"
                    f"<form method=post><input name=code value='{code}'> "
                    "<button name=answer value=allow>Allow</button> <button name=answer value=deny>Deny</button></form>")
            payload = page.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _answer(self, method):
            if urlparse(self.path).path == "/activate":
                return self._activate(method)
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            status, data, extra = fake.handle(method, self.path, body=body, headers=dict(self.headers))
            payload = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            for name, value in extra.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            self._answer("GET")

        def do_POST(self):
            self._answer("POST")

        def do_PUT(self):
            self._answer("PUT")

        def do_DELETE(self):
            self._answer("DELETE")

        def log_message(self, fmt, *args):  # keep tokens out of logs
            return

    server = ThreadingHTTPServer((host, port), Handler)
    server.serve_forever()
