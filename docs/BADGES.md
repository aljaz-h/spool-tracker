# Badges and levels

Spool awards badges for what you watch. There are 81 badges in ten categories: Milestones, Movies, TV shows, Anime, People, Genres, Discovery, Habits, Household and One-offs. 69 of them have up to ten tiers; the 12 one-offs are earned once. Everything is counted from your whole watch history (Nuvio sync, Trakt and other imports, manual logging) and rebuilt after an import. Earned tiers are kept even if a title is deleted later.

The badges feature is inspired by WeTrakr and Cinetrak.

## XP

| Tier | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 |
|---|---|---|---|---|---|---|---|---|---|---|
| XP | 5 | 10 | 20 | 40 | 80 | 120 | 170 | 230 | 300 | 400 |
| Genre badges | 3 | 5 | 10 | 20 | 40 | 60 | 85 | 115 | 150 | 200 |

Genre badges give half, rounded up. A one-off gives 50 XP. How rare a tier is in the household is shown on the badge, but gives no extra XP (until 0.215.2 a tier fewer than a quarter of the household held paid 1.5x, so levels depended on household size). Every tier of every badge gives 80,959 XP.

## Tiers and rims

The rim shows how far a badge has come: bronze for tiers 1-2, silver 3-4, gold 5-6, platinum 7-8 (`#86cbbb`), diamond 9-10 (`#8cb4f2`). The six Milestones have no rim: each tier has its own name and colour (Streak keeper goes Spark, Ember, Candle ... and a new tier reads "Bonfire is now Blaze"), drawn as a layered glyph. One-offs have a gold rim and no tier number.

The first five goals and the XP of the 29 badges from before 0.214.0 did not change, so no one lost a tier.

## Levels

100 levels. Level L needs `96 * (L - 1) + 4 * (L - 1)^2` XP: level 2 at 100, level 51 at 14,800, level 100 at 48,708. Every ten levels make a rank:

| Levels | Rank | XP from |
|---|---|---|
| 1-10 | Newcomer | 0 |
| 11-20 | Explorer | 1,360 |
| 21-30 | Regular | 3,520 |
| 31-40 | Cinephile | 6,480 |
| 41-50 | Curator | 10,240 |
| 51-60 | Expert | 14,800 |
| 61-70 | Virtuoso | 20,160 |
| 71-80 | Master | 26,320 |
| 81-90 | Grandmaster | 33,280 |
| 91-100 | Legend | 41,040 |

The formula, the names and `MAX_LEVEL` live in `tracker/badges.py`. Levels are always calculated from the stored XP, so changing the formula never resets anyone. Level-ups reached before 0.214.0 (on the old ten-level scale) keep the name they had in the activity feed.

You can pin your rank number + 2 badges, between 3 and 10.

## Medals

Flat inline SVGs from `tracker/badge_medals.py`. The level medal shows the level number on a face in the rank's colour; the rim goes one metal up every two ranks. On avatars the level is a small disc (a pill for "100"). All of them are on the UI kit page (`/ui-kit/`).

## Title details

Some badges need more than the play history: countries, studios, directors, original language, collections and season totals. A background job (`fill_title_details`) fetches them from TMDB in small batches after an update, after an import and nightly, below TMDB's rate limit. Titles TMDB no longer has are skipped and tried again after 30 days. Progress is in Settings, Maintenance.

## Privacy

Settings, Preferences, Badges has three switches: show my badges to the household, badge notifications, and post badges to the activity feed. Someone else's badges, level and pinned badges are only shown when they show their badges and share their activity. A profile with badges turned off shows no medal. Hidden one-offs show only a lock until they are earned; their names are never sent to the page.

## Rebuilding

Badges are rebuilt in the background on the next full page after the history changes, and after an import or sync. `manage.py rebuild_badges` recounts every profile at once. The first rebuild of a profile is silent (no toasts, no feed entries, no level-ups), and so is the one-time recount after upgrading to 0.214.0. Plays with no known time (imports without one) don't count for the time-of-day badges.
