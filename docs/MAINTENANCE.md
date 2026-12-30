← [Back to README](../README.md)

# Updating, rolling back & backups

## Updating

```bash
git pull
docker compose up -d --build
```

Migrations run automatically as part of the `web` service's startup
command — no separate migrate step needed.

## Rolling back

Every push to `master` publishes a Docker image tagged with that commit's
version number (from the `VERSION` file — see [CHANGELOG.md](../CHANGELOG.md)
for what changed in each one), alongside the usual `:latest`. Those tagged
images aren't deleted when a newer one ships, and a version is never
built again once it's out (so its digest doesn't change), so going back to
a known-good version is just pinning to it instead of `:latest`:

- **Pre-built image** (`docker-compose.prod.yml`): change the `image:`
  line for `web`, `worker`, and `scheduler` from
  `ghcr.io/aljaz-h/spool-tracker:latest` to e.g.
  `ghcr.io/aljaz-h/spool-tracker:0.65.1`, then `docker compose up -d`.
- **Built from source** (`docker-compose.yml`): there's no git tag for
  each version, just a VERSION-file bump commit — find it in `git log`
  (`git log -- VERSION`) or the commit history on GitHub, cross-checked
  against [CHANGELOG.md](../CHANGELOG.md)'s dated entries, then
  `git checkout <that commit>` and `docker compose up -d --build`.

Move back to `:latest` (or `git checkout master`) once a fix ships.

**Caveat:** this rolls back the application code, not the database. If
the version you're rolling back from already ran a migration that
changed the schema, an older version's code may not agree with it - for
a pure UI/logic bug this is a non-issue, but if you're unsure, restore
the [database backup](#backups) taken before you upgraded too.

## Publishing images (for the maintainer)

A push to `master` builds and publishes the image for the version in
`VERSION` (`:VERSION`, `:latest` and the commit's own tag), then posts it to
Discord (`.github/workflows/docker-publish.yml`):

- **A version is published once.** Before building, the workflow asks the
  registry whether `ghcr.io/aljaz-h/spool-tracker:VERSION` exists
  (`scripts/image_tag_state.sh`). If it does, the workflow stops with an
  error and builds nothing: bump `VERSION` and `CHANGELOG.md` to ship the
  change. Only a clear "not found" from the registry counts as new; if the
  registry doesn't answer, or answers anything unclear, the workflow stops
  too. Run it again once the registry answers.
- **Docs and tests don't build.** A push that only changes `docs/`, the
  README, `tracker/tests*.py`, `tracker/test_samples/`, `scripts/test.ps1`
  or `docker/test.Dockerfile` starts no build at all.

### Finishing a release that stopped halfway

When the version's image is published but `:latest` wasn't moved, or the
Discord post failed. Nothing is built; `:latest` is pointed at the image
that already exists, with the same digest.

1. Check what is missing. Compare the digests of the version and `:latest`:

   ```bash
   docker buildx imagetools inspect ghcr.io/aljaz-h/spool-tracker:VERSION --format '{{json .Manifest.Digest}}'
   docker buildx imagetools inspect ghcr.io/aljaz-h/spool-tracker:latest --format '{{json .Manifest.Digest}}'
   ```

   Same digest: `:latest` is fine, only the Discord post may be missing.
   The version itself not found: nothing was published; fix the cause and
   push again, this is not a halfway release.
2. On GitHub, open **Actions > Finish a release (by hand) > Run workflow**,
   on `master`.
3. Enter the version. It must be the one in `VERSION` on `master` (an older
   one is refused, so `:latest` never moves back) and already published
   (anything else is refused too).
4. Tick **Point :latest at this version** if `:latest` is behind, and
   **Post this version to Discord** only if the post is missing (it is off
   by default, so a release isn't announced twice).
5. Run it. The log ends with `:latest now points at VERSION (sha256:...)`;
   check that digest against step 1.

To check the `:latest` step without changing anything:
`bash scripts/point_latest.sh VERSION --dry-run` (e.g. `0.215.2`) prints the digest
`:latest` would get and writes nothing.

## Backups

- `db_data` (Postgres) is the one that matters — it holds all watch
  history, titles, lists, and accounts.
- `media_data` currently only holds transient CSV-import temp files that
  are deleted right after each import completes; nothing long-lived lives
  there yet.
- `redis_data` is cache/broker state, safe to lose.

```bash
docker compose exec db pg_dump -U spool spool > backup.sql
```

## Titles TMDB removes

TMDB deletes titles now and then. Settings > Server > Integrations has a
switch, off by default, "Keep a copy of titles in case TMDB removes them":
with it on, Spool keeps a compressed copy of TMDB's answers for every
title someone watched, is watching or has on a list (the `TmdbCopy`
table; saved pictures of removed titles in `media_data` under
`tmdb_saved/`). TMDB's terms limit how long its data may be stored, so a
copy of a title still on TMDB is refreshed at least every 5 months (airing
shows nightly) and deleted when nobody tracks the title. Turning the
switch off deletes the copies of titles still on TMDB with the next
nightly run; copies of removed titles stay.

A title counts as removed after TMDB answers 404 for it on two different
days. Settings > Maintenance lists removed titles, with "Look again" and
"Use another TMDB entry" (a TMDB id or a themoviedb.org address). The
nightly job is `tracker.tasks.tmdb_copies_nightly` (04:10).

## Replacing a weak secret key or database password

Before 0.215.1, `setup.ps1` run in Windows PowerShell 5.1 (the PowerShell
built into Windows) wrote a `DJANGO_SECRET_KEY` and `DB_PASSWORD` made only
of zeros. `setup.sh` and PowerShell 7 were not affected. Since 0.215.1 Spool
shows the owner a warning at the top of every page and in the log while
either one is only zeros, and the setup scripts stop instead of writing one.

**Check:** run this next to your `.env`. No output means your values are fine.

```powershell
Select-String -Path .env -Pattern '^(DJANGO_SECRET_KEY|DB_PASSWORD)=0+$'
```

```bash
grep -E '^(DJANGO_SECRET_KEY|DB_PASSWORD)=0+$' .env
```

**0. Update Spool to 0.215.1 or newer first** (see [Updating](#updating)).
Older versions don't know `OLD_SECRET_KEY`, and with a new key every page
shows an error.

**1. Back up the database first**, while Spool is running:

```bash
docker compose exec db pg_dump -U spool spool > backup-before-new-key.sql
```

**2. Make a new random value** (64 characters) for each line the check
printed. PowerShell:

```powershell
$b = New-Object byte[] 32; $r = [System.Security.Cryptography.RandomNumberGenerator]::Create(); $r.GetBytes($b); -join ($b | ForEach-Object { $_.ToString('x2') })
```

or `openssl rand -hex 32` on Linux and macOS.

**3. DB_PASSWORD:** the database keeps the password it was created with, so
change it there first, while the stack is running:

```bash
docker compose exec db psql -U spool -d spool -c "ALTER USER spool WITH PASSWORD '<new value>';"
```

Then put the new value in `.env` as `DB_PASSWORD` and inside
`DATABASE_URL` (`postgres://spool:<new value>@db:5432/spool`).

**4. DJANGO_SECRET_KEY:** in `.env`, rename the old line to `OLD_SECRET_KEY`
and add the new key under it:

```
OLD_SECRET_KEY=<the old value, here 64 zeros>
DJANGO_SECRET_KEY=<new value>
```

**5. Restart** with `docker compose up -d`. Before the web server, the worker
and the scheduler use anything, Spool re-encrypts every saved token and key
with the new key, in one go. If it is stopped halfway, nothing is half done,
and the next start finishes it.

**6. Delete the `OLD_SECRET_KEY` line** once Spool tells you to (a banner
for the owner: "Everything uses the new secret key"), and restart again.
`OLD_SECRET_KEY` is only used to read saved values, never for sign-ins or
links.

### What changes with a new secret key

- **Everyone is signed out**, on every device, and signs in again with their
  own username and password.
- **Two-factor sign-in keeps working**: the authenticator app codes and the
  backup codes stay the same.
- **Calendar feed links, API tokens** (scrobbling, reports) **and shared
  Wrapped links** keep working.
- **An "Undo" that was still on screen** stops working.
- **Connected services, keys under Settings > Server, push notification
  links, backup sign-ins and browser notifications** keep working when
  `OLD_SECRET_KEY` is set as in step 4.

If you changed the key **without** `OLD_SECRET_KEY`, Spool still works, but
treats every saved value it can't read as not set: syncs with Trakt, Simkl,
WeTrakr, MyAnimeList, TMDB, AniList, Kitsu and Nuvio stop, the keys under
Settings > Server count as empty, and push notification links, Google
Drive/Dropbox/WebDAV backups and browser notifications pause. The owner's
banner lists them by name. Nothing is deleted: add the old key as
`OLD_SECRET_KEY` and restart, and they all work again. If you don't have the
old key any more, connect those services and enter those keys again. For
browser notifications, give Spool a new push key in `.env` (the saved one is
kept but no longer used):

```bash
docker compose exec web python -c "from py_vapid import Vapid, b64urlencode; v = Vapid(); v.generate_keys(); print(b64urlencode(v.private_key.private_numbers().private_value.to_bytes(32, 'big')))"
```

Put the output in `.env` as `WEB_PUSH_VAPID_PRIVATE_KEY=<output>`, restart,
and turn notifications on again on each device.

### If Spool could be reached from the internet with the all-zero key

Spool keeps sign-ins in its database, so the key alone doesn't let somebody
sign in. But everything Spool encrypts with it (the tokens of connected
services, the keys under Settings > Server) could be read by anyone who got a
copy of the database, and the database password was zeros too. To be safe,
after the steps above:

- change your own password, and ask everyone in the household to change
  theirs;
- disconnect and reconnect every connected service (Settings > Connected
  apps), and make new keys for the ones under Settings > Server on the
  services' own sites, so that tokens somebody may have copied stop working.

If Spool was only on your home network, the new key and password are enough.

## Finding slow queries

**Settings → Logs → Slow queries** (owner only) lists the
slowest database queries since statistics were last reset - by total time,
by average time, or by how often they run - with how many of their reads
came from cache, plus the tables Postgres mostly reads start to finish
instead of through an index (probable missing indexes). Anything averaging
over 100 ms is flagged. It reads Postgres's own `pg_stat_statements`
extension, so it also covers background tasks and the nightly sync, not just
web requests. "Reset statistics" clears the counters, handy right after a fix
to see whether it helped.

**Turning it on for an existing install:** the compose files now start the
database with `shared_preload_libraries=pg_stat_statements` (it has to be
loaded when Postgres starts), and a migration creates the extension. So
after `git pull` / a redeploy, `docker compose up -d` recreates the
database container once. That is a few seconds of downtime while Postgres
restarts; your data lives in the `db_data` volume and is untouched, but it
is a good moment to take a [backup](#backups) first. Collection costs
roughly 1-3% of database time. The panel says what is missing if it is not
working yet.

On SQLite (the no-Docker dev setup) there is nothing to read; set
`SILK_ENABLED` (see [CONFIGURATION.md](CONFIGURATION.md)) to profile
requests and their SQL instead.
