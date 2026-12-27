# syntax=docker/dockerfile:1
# Test image for scripts/test.ps1: the project is copied in, not mounted,
# because a mounted Windows folder makes every file read slow. Layers are
# ordered so a code change only re-copies the code: the Python and Node
# packages are reused until requirements.txt or package-lock.json change.
# Never pushed, never used to run the app. No Playwright browser: the
# browser tests (tagged "browser") are left out here and run on Windows instead.

FROM node:20-slim AS css
WORKDIR /app
COPY package*.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit --no-fund
COPY static ./static
COPY tracker ./tracker
RUN npx @tailwindcss/cli -i ./static/src/app.css -o ./static/dist/app.css --minify

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DJANGO_SETTINGS_MODULE=spool.settings_test \
    DATABASE_URL=sqlite:////tmp/unused.sqlite3 \
    MEDIA_ROOT=/tmp/media
WORKDIR /app
COPY requirements.txt .
# Downloads stay in a build cache, so a change to requirements.txt only
# fetches what is new instead of every package again.
RUN --mount=type=cache,target=/root/.cache/pip pip install -r requirements.txt
# Test image only: lets the parallel runner report a failing test's
# traceback instead of aborting the whole run on the first failure.
RUN --mount=type=cache,target=/root/.cache/pip pip install tblib==3.1.0
COPY . .
COPY --from=css /app/static/dist/app.css ./static/dist/app.css
RUN DJANGO_SECRET_KEY=build-only python manage.py collectstatic --noinput -v 0
