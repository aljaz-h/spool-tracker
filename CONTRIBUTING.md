# Contributing to Spool

Thanks for considering a contribution. Spool is a small, self-hosted project,
so keep expectations proportionate — a focused bug fix or a well-scoped
feature is easier to review and merge than a sweeping rewrite.

## Dev setup

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for running Spool locally
without Docker (venv, Tailwind watch mode, sqlite fallback, seeding demo
data).

## Running the tests

- **Fastest: in Docker, in parallel.** `scripts\test.ps1` builds a small
  test image (the project is copied in, not mounted; only changed files
  are copied again) and runs the suite with every core Docker has but one,
  SQLite in memory and no network. The container is removed afterwards, and
  it never touches the app's own containers, volumes or `.env`. Give it
  class names to run just those, the same way:
  `scripts\test.ps1 SeedDemoCommandTests` (`tracker.tests.` is assumed),
  or any full label. `-Durations 20` lists the slowest tests.
- **On Windows, one process:**
  `python manage.py test tracker --settings=spool.settings_test` with
  `DATABASE_URL=sqlite:///some/scratch.sqlite3` (otherwise the address in
  your `.env` is used). Use the venv's own Python. Don't add `--parallel`
  on Windows: Django's multiprocessing runner crashes there (`cannot
  pickle 'traceback' object`).
- **Browser tests** (`tracker.tests_browser`) need Chromium, so they skip
  in Docker. Run them on Windows when pages, styles or scripts changed:
  `python manage.py test tracker.tests_browser --settings=spool.settings_test`.

### When to run what

- While working: only the test classes for what you changed.
- The full suite: once at the end of a task, and once on a fresh clone
  before a release. After changes to text, images or documentation only,
  no full suite.
- After a failure: run only the failed tests until they pass, then the
  full suite once.
- Normal password hashing (`--settings=spool.settings`) only for the
  sign-in, password and 2FA tests; everything else uses
  `spool.settings_test` (fast hashing, no network, no Redis).
- Never start a second full run while one is running. If a run takes more
  than 3 times as long as usual, stop it and report it.
- No open-ended searches or cleanups nobody asked for: put them on a list.
- Screenshots: only the pages that changed
  (`python scripts/screenshots.py --changed`, or name the pages), taken in
  parallel with one saved sign-in. The first run signs in with
  `SPOOL_SHOT_USERNAME` / `SPOOL_SHOT_PASSWORD` from the environment (a
  demo account, so the pictures hold demo data) and keeps the sign-in in
  `.screenshots/signin.json`. That folder is ignored by git and Docker:
  never commit the saved sign-in. `--sizes desktop,phone` adds phone shots.

## Before opening a PR

- **Run the full test suite** and make sure it's green (see above).
- **Rebuild Tailwind** (`npm run build:css`) if you added or changed any
  template class combinations — the compiled CSS only contains classes it
  has actually seen used somewhere in the templates at build time.
- **Bump `VERSION`** (semantic versioning) **and add a dated entry to
  `CHANGELOG.md`** (Keep a Changelog format) for any change to the app
  itself — one entry per logical change, not per commit. Repo-only
  changes (README/docs, CI workflows, `.md` files) don't get a bump.
- Keep changes scoped to what the PR describes. If you spot an unrelated
  issue while working, mention it in the PR description or open a separate
  issue rather than folding an unrelated fix in.

## Reporting bugs / requesting features

Open a GitHub issue. For bugs, include: what you expected, what happened
instead, and enough context to reproduce it (Spool version, browser if
it's a UI issue, relevant log output from `docker compose logs web` if
it's a backend error).

## Reporting a security issue

See [SECURITY.md](SECURITY.md) — please don't open a public issue for
anything that looks like a vulnerability.
