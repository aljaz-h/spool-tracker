"""A fake Nuvio server, for tests and for a test stack (manage.py fake_nuvio).

Spool must never talk to the real Nuvio while it is being built or tested.
This answers the same requests Spool makes (Supabase auth + /rest/v1/rpc/
functions, as Nuvio's open-source apps call them) from memory:

- /auth/v1/token?grant_type=password|refresh_token: the refresh token is
  replaced on every use, like the real one.
- sync_pull_profiles, sync_pull_watched_items (page/page_size),
  sync_pull_watch_progress, sync_pull_library (limit/offset), and the delta
  functions with an event cursor.
- sync_push_watched_items and sync_push_library_items add or update by key,
  like an upsert, and answer 200 with an empty body, as the real ones do.
- limit_next makes a function (or "token" for the sign-in) answer 429 once,
  with a Retry-After header when given.
- Any delete function answers 400 and is remembered, so a test can prove
  Spool never asked for one.

Written from the request and response shapes only; nothing of Nuvio's own
code is in here."""

import itertools
import json
import secrets
from contextlib import contextmanager
from unittest import mock
from urllib.parse import parse_qs, urlparse


class FakeNuvio:
    def __init__(self, email="tester@example.com", password="pw", profiles=(1,)):
        self.email, self.password = email, password
        self.refresh_tokens = set()
        self.access_tokens = set()
        self.profiles = {p: {"watched": {}, "progress": {}, "library": {}} for p in profiles}
        self.events = {"watched": [], "progress": [], "library": []}  # (event_id, profile, operation, row)
        self._ids = itertools.count(1)
        self.calls = []  # (function, params)
        self.refused = []  # functions Spool must never call
        self.fail_next = {}  # function -> HTTP status to answer once
        self.limit_next = {}  # function or "token" -> Retry-After value (or None) for one 429

    # ---- seeding ----------------------------------------------------------

    def issue_refresh_token(self):
        token = "rt-" + secrets.token_hex(8)
        self.refresh_tokens.add(token)
        return token

    def add_watched(self, profile, content_id, content_type, watched_at, title="", season=None, episode=None):
        row = {"content_id": content_id, "content_type": content_type, "title": title, "season": season,
               "episode": episode, "watched_at": watched_at, "profile_id": profile}
        self.profiles[profile]["watched"][(content_id, season, episode)] = row
        self.events["watched"].append((next(self._ids), profile, "upsert", dict(row)))
        return row

    def remove_watched(self, profile, content_id, season=None, episode=None):
        row = self.profiles[profile]["watched"].pop((content_id, season, episode))
        self.events["watched"].append((next(self._ids), profile, "delete", dict(row)))

    def add_progress(self, profile, content_id, content_type, position, duration, last_watched, season=None, episode=None):
        """A Continue Watching entry (position/duration in ms, last_watched
        epoch ms), keyed like Nuvio's progress_key."""
        key = f"{content_id}_s{season}e{episode}" if season is not None else content_id
        row = {"progress_key": key, "content_id": content_id, "content_type": content_type, "video_id": content_id,
               "season": season, "episode": episode, "position": position, "duration": duration,
               "last_watched": last_watched, "profile_id": profile}
        self.profiles[profile]["progress"][key] = row
        self.events["progress"].append((next(self._ids), profile, "upsert", dict(row)))
        return row

    def add_library(self, profile, content_id, content_type, name, status=None, added_at=0, poster=None):
        row = {"content_id": content_id, "content_type": content_type, "name": name, "poster": poster,
               "added_at": added_at, "status": status, "status_updated_at": added_at if status else None,
               "profile_id": profile}
        self.profiles[profile]["library"][(content_id, content_type)] = row
        self.events["library"].append((next(self._ids), profile, "upsert", dict(row)))
        return row

    def watched(self, profile=1):
        return self.profiles[profile]["watched"]

    def library(self, profile=1):
        return self.profiles[profile]["library"]

    def writes(self, function):
        return [params for name, params in self.calls if name == function]

    # ---- requests ---------------------------------------------------------

    def handle(self, url, params=None, body=None, headers=None):
        """(status, json body) for one POST; a body of None is an empty one."""
        status, data, _headers = self.respond(url, params=params, body=body, headers=headers)
        return status, data

    def respond(self, url, params=None, body=None, headers=None):
        """(status, json body or None for an empty body, response headers)."""
        parsed = urlparse(url)
        name = "token" if parsed.path.endswith("/auth/v1/token") else parsed.path.rsplit("/", 1)[-1]
        if name in self.limit_next:
            retry_after = self.limit_next.pop(name)
            self.calls.append(("429:" + name, body or {}))  # refused: not a write
            return 429, {"message": "too many requests, try again later"}, (
                {"Retry-After": str(retry_after)} if retry_after is not None else {}
            )
        status, data = self._answer(url, params=params, body=body, headers=headers)
        return status, data, {}

    def _answer(self, url, params=None, body=None, headers=None):
        parsed = urlparse(url)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        query.update(params or {})
        body = body or {}
        if parsed.path.endswith("/auth/v1/token"):
            return self._token(query.get("grant_type"), body)
        if "/rest/v1/rpc/" not in parsed.path:
            return 404, {"message": "not found"}
        function = parsed.path.rsplit("/", 1)[-1]
        token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        if token not in self.access_tokens:
            return 401, {"message": "JWT expired"}
        self.calls.append((function, body))
        if function in self.fail_next:
            return self.fail_next.pop(function), {"message": "fake failure"}
        if "delete" in function:
            self.refused.append(function)
            return 400, {"message": "Spool must never delete"}
        handler = getattr(self, "_" + function, None)
        if handler is None:
            return 404, {"message": f"no function {function}"}
        return 200, handler(body)

    def _token(self, grant, body):
        if grant == "password":
            if body.get("email") != self.email or body.get("password") != self.password:
                return 400, {"error": "invalid_grant", "error_description": "Invalid login credentials"}
        elif grant == "refresh_token":
            old = body.get("refresh_token")
            if old not in self.refresh_tokens:
                return 400, {"error": "invalid_grant", "error_description": "Refresh Token Not Found"}
            self.refresh_tokens.discard(old)  # rotated, like the real one
        else:
            return 400, {"error": "unsupported_grant_type"}
        access = "at-" + secrets.token_hex(8)
        self.access_tokens.add(access)
        return 200, {"access_token": access, "refresh_token": self.issue_refresh_token(), "expires_in": 3600}

    def _profile(self, body):
        return self.profiles[int(body.get("p_profile_id"))]

    def _sync_pull_profiles(self, body):
        return [{"profile_index": p, "name": f"Profile {p}"} for p in self.profiles]

    def _sync_pull_watched_items(self, body):
        rows = sorted(self._profile(body)["watched"].values(), key=lambda r: (r["watched_at"], r["content_id"]))
        page, size = int(body.get("p_page", 1)), int(body.get("p_page_size", 500))
        return rows[(page - 1) * size: page * size]

    def _sync_pull_watch_progress(self, body):
        return list(self._profile(body)["progress"].values())[: int(body.get("p_limit", 200))]

    def _sync_push_watched_items(self, body):
        profile = int(body["p_profile_id"])
        for item in body.get("p_items", []):
            self.add_watched(profile, item["content_id"], item["content_type"], item["watched_at"],
                             title=item.get("title", ""), season=item.get("season"), episode=item.get("episode"))

    def _sync_pull_library(self, body):
        rows = sorted(self._profile(body)["library"].values(), key=lambda r: (r["added_at"], r["content_id"]))
        offset, limit = int(body.get("p_offset", 0)), int(body.get("p_limit", 500))
        return rows[offset: offset + limit]

    def _sync_push_library_items(self, body):
        profile = int(body["p_profile_id"])
        for item in body.get("p_items", []):
            self.add_library(profile, item["content_id"], item["content_type"], item.get("name", ""),
                             status=item.get("status"), added_at=item.get("added_at", 0), poster=item.get("poster"))

    def _cursor(self, kind, body):
        profile = int(body["p_profile_id"])
        ids = [e for e, p, _op, _row in self.events[kind] if p == profile]
        return max(ids) if ids else 0

    def _delta(self, kind, body):
        profile, since = int(body["p_profile_id"]), int(body.get("p_since_event_id", 0))
        limit = int(body.get("p_limit", 900))
        rows = [{"event_id": e, "operation": op, **row} for e, p, op, row in self.events[kind] if p == profile and e > since]
        return rows[:limit]

    def _sync_get_watched_items_delta_cursor(self, body):
        return self._cursor("watched", body)

    def _sync_pull_watched_items_delta(self, body):
        return self._delta("watched", body)

    def _sync_get_watch_progress_delta_cursor(self, body):
        return self._cursor("progress", body)

    def _sync_pull_watch_progress_delta(self, body):
        return self._delta("progress", body)

    def _sync_get_library_delta_cursor(self, body):
        return self._cursor("library", body)

    def _sync_pull_library_delta(self, body):
        return self._delta("library", body)

    # ---- in tests ---------------------------------------------------------

    @contextmanager
    def patched(self):
        """Routes integrations.nuvio's requests.post to this fake."""

        import json as json_module

        import requests

        def post(url, timeout=None, params=None, headers=None, json=None, **kwargs):
            status, data, extra = self.respond(url, params=params, body=json, headers=headers)
            # A real Response, so an empty body fails .json() exactly as it
            # does against the real Nuvio.
            response = requests.Response()
            response.status_code = status
            response.reason = "fake"
            response.url = url
            response.headers.update({"Content-Type": "application/json", **extra})
            response._content = b"" if data is None else json_module.dumps(data).encode()
            return response

        with mock.patch("tracker.integrations.nuvio.requests.post", side_effect=post):
            yield self


def serve(fake, host="0.0.0.0", port=8299):
    """Serves a FakeNuvio over HTTP (manage.py fake_nuvio)."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            status, data, extra = fake.respond(self.path, body=body, headers={"Authorization": self.headers.get("Authorization", "")})
            payload = b"" if data is None else json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for key, value in extra.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):  # keep tokens out of logs
            return

    server = ThreadingHTTPServer((host, port), Handler)
    server.serve_forever()
