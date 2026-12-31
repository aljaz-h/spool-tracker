<p align="center">
  <img src="docs/images/banner.png" alt="Spool" width="640">
</p>

<p align="center">
  <a href="https://github.com/aljaz-h/spool-tracker/actions/workflows/docker-publish.yml"><img src="https://github.com/aljaz-h/spool-tracker/actions/workflows/docker-publish.yml/badge.svg" alt="Docker image build status"></a>
  <img src="https://img.shields.io/badge/Django-5.2%20LTS-0C4B33?logo=django&logoColor=white" alt="Django 5.2 LTS">
  <img src="https://img.shields.io/badge/docker-compose-2496ED?logo=docker&logoColor=white" alt="Docker Compose">
</p>

<p align="center">
  Track what your household watches - movies, TV, and anime - on your own
  server, not someone else's. A self-hosted Trakt/Simkl/WeTrakr
  alternative: Django + Postgres + Redis/Celery, server-rendered with HTMX,
  shipped as a five-container Docker Compose stack you can be running in
  under five minutes.
</p>

> **Why not just use Trakt or Simkl?** Your watch history stays on your
> own server instead of a third party's - no account limits, no ads, no
> paywalled features, and multiple household members can share one
> instance without separate paid accounts each.

## Screenshots

Every screenshot below is a real render of the app, nothing mocked up. The
household in them is made up: four demo profiles with generated watch
history for real TMDB titles, so no real person's data is shown.

|  |  |
|---|---|
| ![Dashboard](docs/images/screenshots/dashboard.webp) Dashboard - continue watching, up next, your lists | ![Discover](docs/images/screenshots/discover.webp) Discover - a trending showcase, then popular/upcoming/top rated, live from TMDB |
| ![Title detail](docs/images/screenshots/title-detail.webp) Title detail - episodes, cast and crew, lists, recommend-to-a-housemate | ![Stats](docs/images/screenshots/stats.webp) Stats - watch time by month, streaks, level and badges |
| ![History](docs/images/screenshots/history.webp) History - a year heatmap, then every play, day-grouped, filterable | ![Activity](docs/images/screenshots/activity.webp) Activity - household feed and leaderboard |

<p align="center"><img src="docs/images/screenshots/calendar.webp" alt="Calendar" width="720"><br>Calendar - episodes, season premieres and movie releases from what you're watching and your watchlists, plus My schedule for your evenings</p>

|  |  |
|---|---|
| ![Lists](docs/images/screenshots/lists.webp) Lists - shared and private, plus "Surprise me" | ![Badges](docs/images/screenshots/badges.webp) Badges - 81 badges, most with up to ten tiers, and levels up to 100 |

A household member can each get their own profile, watch history, lists,
and stats on one instance. History can be logged manually, imported from
a file (CSV, JSON or ZIP, or an export from IMDb, Letterboxd, TV Time or an
anime list), or synced automatically from a connected account.

## Features

- Dashboard: continue watching, up next, recently added to lists, quick stats
- Quick search from anywhere: press `/`, type, pick a result with the arrow keys
- Discover for movies, TV and anime: a trending showcase, then trending / popular / upcoming / top rated from TMDB, with filters and Hide watched
- Full watch history with filters, pagination, and per-item removal
- Calendar of upcoming episodes/season premieres/movie releases, synced nightly from TMDB for anything you're watching, have watchlisted, or have watch history for
- Shared and private lists (shared lists are creator-only for edit/delete)
- Stats: watch streaks, genre breakdown, year breakdown, activity heatmap, taste compatibility with other profiles
- [Badges](docs/BADGES.md): 81 badges, most with up to ten tiers, and XP that takes you through 100 levels
- Wrapped: one page for a month, a year or all time, made for you on the 1st with a notification, a story to play, and a share picture in three sizes
- [My schedule](docs/SCHEDULE.md): your lists fitted into your free evenings, with a finish-line estimate
- Two-factor sign-in with any authenticator app, plus backup codes
- Recommend a title to a housemate - including an anonymous "mystery" recommendation
- Anime enrichment via MyAnimeList (score, studio, source, filler/recap episode badges) and automatic season-numbering reconciliation against TMDB - no separate account or API key needed
- Content warnings from [DoesTheDogDie.com](https://www.doesthedogdie.com) on a title's page, only when you ask for them, with your own topics first. Optional: set `DOESTHEDOGDIE_API_KEY` or add the key in Settings > Integrations. Their free plan is for non-commercial use only and allows 1,000 requests a month, so each Spool server needs its own key; Spool keeps a shared copy per title and stops new lookups at 950
- Activity feed across profiles (only shown once a second profile exists)
- Per-title activity timeline: your plays grouped into sittings (a one-night binge by time of day, a slow watch on a proportional axis, a movie's rewatches over the years), plus a Household view of who else has watched it and how far they are - only profiles that share their activity appear
- Import Review: CSV/JSON/ZIP file import (with column-mapping), IMDb/Letterboxd/TV Time/anime list files, and the first sync of any connected account all scan and stage what they'd bring in - filterable, selectable, nothing written until you confirm
- Connect Trakt, Simkl, WeTrakr, TMDB or MyAnimeList, Nuvio with email and password, or AniList and Kitsu by username, + a background sync that keeps them up to date - a large first WeTrakr import that outlasts the free plan's daily quota pauses and resumes automatically, never gets stuck or fails
- [Automatic backups](docs/BACKUPS.md) per profile, on a schedule, to a server folder, WebDAV (Nextcloud/NAS), Google Drive, or Dropbox - plus a one-off full export/import
- A generic [Scrobble API](docs/SCROBBLE_API.md) for any player/script, and a read-only [Reports API](docs/REPORTS_API.md) for external services like spool-wrapped
- [Push notifications](docs/NOTIFICATIONS.md) to your phone or computer (browser and installed-app push), and to Discord/Slack/Telegram/Pushover/Teams/Webex via Apprise, self-service per profile, mirroring a subset of the in-app bell

## Get started

```bash
git clone https://github.com/aljaz-h/spool-tracker.git
cd spool-tracker
./setup.sh          # or .\setup.ps1 on Windows - writes a working .env and brings the stack up
```

Already running other Docker Compose stacks and don't want to clone the
repo? See [Quick start → deploying the pre-built image](docs/QUICKSTART.md#deploying-without-cloning-the-repo-pre-built-image)
instead.

## Documentation

| Guide | |
|---|---|
| 🚀 **[Quick start](docs/QUICKSTART.md)** | Docker Compose install (from source or the pre-built image), first login. |
| ⚙️ **[Configuration](docs/CONFIGURATION.md)** | Every `.env` variable and `docker-compose.yml`/`docker-compose.prod.yml` setting. |
| 🔗 **[Importing your data](docs/IMPORTING.md)** | Connecting Trakt/Simkl/WeTrakr/Nuvio/TMDB/MyAnimeList/AniList/Kitsu, file imports, posters, duplicate-title cleanup. |
| 📡 **[Scrobble API](docs/SCROBBLE_API.md)** | A generic webhook for any player or script to report watches directly - no per-app integration needed. |
| 📊 **[Reports API](docs/REPORTS_API.md)** | Read-only watch-history access for external services like spool-wrapped, opt-in per profile. |
| 🔔 **[Push notifications](docs/NOTIFICATIONS.md)** | Mirror the bell to Discord/Slack/Telegram/Pushover/Teams/Webex via Apprise - which notifications, which services, and why not the rest of Apprise's catalog. |
| 🗓️ **[My schedule](docs/SCHEDULE.md)** | An opt-in "what should I watch tonight?" planner: your lists fitted into your free evenings, ticked off automatically from your watch history, with a finish-line estimate. |
| 💾 **[Backups](docs/BACKUPS.md)** | Full export/import, and scheduled automatic backups to a server folder, WebDAV, Google Drive, or Dropbox. |
| 🛠️ **[Updating & rollback](docs/MAINTENANCE.md)** | Updating, rolling back a bad release, raw database backup. |
| ⚠️ **[Known limitations](docs/LIMITATIONS.md)** | What's unverified, out of scope, or not built yet. |
| 💻 **[Local development](docs/DEVELOPMENT.md)** | Running without Docker. |
| 🤝 **[Contributing](CONTRIBUTING.md)** | Dev setup expectations, PR checklist. |
| 📝 **[Changelog](CHANGELOG.md)** | What shipped in each version. |

Bug reports and feature requests are welcome as
[GitHub issues](https://github.com/aljaz-h/spool-tracker/issues) - see
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for community guidelines and
[SECURITY.md](SECURITY.md) for reporting a vulnerability.
