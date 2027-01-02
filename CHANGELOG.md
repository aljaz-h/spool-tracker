# Changelog

All notable changes to Spool are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning is
[Semantic Versioning](https://semver.org/) (`MAJOR.MINOR.PATCH`) — patch
for fixes, minor for new features, major for anything requiring a manual
migration/env step or breaking an existing workflow.

## [Unreleased]

### Planned
- Exact anime times for later seasons: follow AniList's season links by id
  from the stored MyAnimeList id to the season that is airing.

## [0.223.1] - 2027-01-02

### Added
- **See activity** for the live watching add-on (SPL-77): a button on the
  Nuvio card's Live watching add-on row opens what the add-on received,
  newest first, with what Spool did with each message (added to history,
  updated Continue watching, already there, or ignored and why) and
  whether it went on to WeTrakr. "Last message ... ago" or "Nothing
  received yet" at the top; the page updates itself every 5 seconds.
  Repeated updates of the same episode are one line. Kept: the last 100
  messages and 7 days per person, cleaned as new ones come in. Only your
  own activity; the link, IP addresses and the requests are never saved,
  and a wrong link saves nothing. Saving it can never slow down or stop a
  watch. With a link, the row's buttons sit below its text.

### Fixed
- The WeTrakr card no longer has an empty gap above "Last sent" when it is
  shorter than the card beside it (SPL-75, part).
- "Sending to Wetrakr" now says "Sending to WeTrakr" (SPL-75, part).

### Tests
- `tests_addon_activity_spl77.py`: the activity list, grouping, reasons,
  keeping 100 / 7 days, privacy, a failing save, WeTrakr, the card name.

### Migrations
- Add-only: 0123 (a new table for the add-on's activity). Existing data
  isn't changed.

## [0.223.0] - 2027-01-02

More of WeTrakr, each part per person and off until that person turns
it on. Where something comes in, a preview comes first.

### Added
- **Get from WeTrakr** (SPL-65): ratings, Watchlist and lists. A check
  shows what would come in (new, already in Spool, not watched, not
  found, locked lists) and nothing is added until you confirm. Once or
  Keep in sync. Ratings go onto the latest watch without a rating and
  never create a watch; a score set in Spool stays. What came from
  WeTrakr is never sent back, and something removed in Spool isn't
  brought back. Only private WeTrakr lists are linked.
- **Show statuses** with WeTrakr (SPL-66): "Get show statuses" (with a
  preview) and "Send show statuses", each one direction. Watching, On
  hold and Dropped; if both sides changed, the newest change wins. A
  status never adds or removes a watch and never touches a finished
  show.
- **Continue watching** with WeTrakr (SPL-67): a movie or episode left
  halfway is kept at the same place in Spool and WeTrakr. "Get Continue
  watching" (with a preview) and "Send Continue watching". It never adds
  or removes a watch or changes a status.
- **Show what I'm playing on WeTrakr** (SPL-67), while the card sends:
  play, pause and stop from the Nuvio add-on and the scrobble link go to
  WeTrakr as they happen, in the background. One viewing is one watch.
- **Ask about watches removed on WeTrakr** (SPL-68): when a play is
  removed there, Spool asks (Remove here too / Keep in Spool) instead of
  removing anything itself. Only that exact play is asked about.
- **WeTrakr's community rating** on title pages (SPL-69): the score out
  of 10 and its votes beside the other scores. Fetched in the background
  and kept for a day; the page never waits for it.

### Changed
- **A lighter WeTrakr sync** (SPL-64): it asks what changed first, so a
  quiet day costs one request, then reads only the changes. The first
  sync after the update reads the old way once, so connected people
  notice nothing. A first import reads much larger pages. WeTrakr's
  daily and per-minute limits are read on every answer: nearly out for
  the day pauses until the next day (`WETRAKR_QUOTA_HEADROOM`, default
  50). If the "what changed" answer is an error, in an unexpected
  shape, or empty although plays changed, that sync reads the old way
  instead. A used-up limit or a 429 still pauses and carries on later.

### Fixed
- A watch sent in Both ways could come back from WeTrakr a fraction of a
  second off and be imported a second time. It is now the same watch.
- A watch sent on its own gets its WeTrakr play id from the answer (which
  names only the play id); watches sent together get theirs when the next
  sync reads them back, as before.
- Matched to WeTrakr's public docs, where the fake had it wrong: ratings
  are read from `interactions.user.rating.rating` (they were never
  imported); a list deleted on WeTrakr is skipped instead of failing
  every later sync (Spool's copy stays); a show status's date is read
  from `interactions.user.tracking.last`, so the newest change really
  wins; an episode WeTrakr doesn't know (`notFound.episodes`) is marked
  not found instead of sent.

### Tests
- The fake WeTrakr serves plays, the change journal, ratings, lists,
  statuses, the playing list, scrobbles and the public catalog.
- A stand-in `post_ratings` in WetrakrPushOptionTaskTests now accepts
  the new `on_response` argument.
- The fake WeTrakr now answers ratings, list deletions, show-status lists
  and unknown episodes as WeTrakr's docs describe; one SPL-66 test reads
  the status from there. New tests for each.
- The fake WeTrakr's `added.plays` carries only `play_id`, as WeTrakr's
  real answer does (0.220.1). New SPL-68 test: watches sent together get
  their play ids from the next sync.

### Migrations
- Add-only, 0116 to 0122: WeTrakr sync state, get-from-WeTrakr records,
  `WatchProgress.status_changed_at`, `WatchEvent.wetrakr_play_id`, the
  new switches (all off) and a shared table for community scores.
  Existing data isn't changed.

## [0.222.0] - 2027-01-02

### Added
- **Live watching add-on for Nuvio** (SPL-62), optional, per person: the
  Nuvio card's **Live watching add-on** row makes a private link to add
  in Nuvio (1.2.0 or later). Start, pause and stop show on Continue
  watching at once, and a stop at 90% or later logs the watch without
  waiting for the sync. A watch reported by the add-on and the sync
  counts once. **Make a new link** stops the old one; disconnecting
  Nuvio, or signing in to another Nuvio account or profile, turns it
  off. The link is hidden in Spool's logs and in Sentry.

### Changed
- **The Nuvio sync reads only what changed** (SPL-61). After the first
  sync, Spool reads Nuvio's change feeds for watch history and Continue
  Watching instead of everything. Anything that looks wrong (an error, a
  feed that went back, events out of order, an empty answer while the
  feed moved on, an answer in an unexpected shape) falls back to a full read,
  and the place is kept only after a sync succeeds, so a failed sync
  loses nothing. Removals in Nuvio never delete anything in Spool.
  Signing in again starts with a full read. Like every other Nuvio read,
  the change feeds pause briefly between pages. A 429 from a change feed
  pauses the sync as in 0.220.1; it never turns into a full read.
- Sentry performance traces go through the same redaction as errors.

### Tests
- `manage.py fake_nuvio`: an in-memory fake Nuvio for a test stack,
  seeded from titles already in the database.
- SyncNuvioHistoryTaskTests now stubs the change-feed position as unknown,
  so its stubbed full reads behave as before.

### Migrations
- Add-only: 0114 (`NuvioConnection.watched_cursor`, `progress_cursor`)
  and 0115 (a new table for the add-on link). Existing data isn't changed.

## [0.221.0] - 2027-01-02

### Added
- **On hold** for shows (SPL-60): "Put on hold" in a show's status menu
  pauses it. It leaves Continue watching and Up next and gets no new
  episode or season alerts; its progress and history stay. Resume, or
  watch an episode, and it is Watching again at the same episode.
  Offered for every show shown as Watching, also imported ones. Works
  without Nuvio and matches Nuvio's On Hold.
- History's Filters can show On hold or Dropped shows, also shows with no
  plays yet.
- **Get library** from Nuvio (SPL-59), a switch on the Nuvio card, per
  person and off by default. Plan to Watch titles go to the Watchlist;
  Watching, Completed, Dropped and On Hold set a show's status where
  Spool has none. A status set in Spool is never overwritten, a status
  never creates watch history, and a title you removed from the
  Watchlist isn't added back.

### Changed
- Home: Continue watching shows every item, newest first, also the ones
  in the hero, on computers and phones. Before, the row left out the
  hero's item, which then couldn't be seen once the hero moved on. Mark
  watched in the hero updates that show's tile in the row, and the other
  way round. A single item shows in both places.
- Logs: one line per sync. Reading, sending history and sending the
  Watchlist come together, like "4 in, 85 sent, Watchlist up to date",
  with the titles under More, or "Nothing new" when nothing changed. A
  part that failed keeps its own line with the reason. The same for
  WeTrakr (read and send).

### Fixed
- A show put On hold stays On hold through Nuvio's Continue Watching
  sync, until Nuvio reports a play newer than the hold. A play after the
  hold from any import resumes it.
- A show whose Continue Watching entry comes in during the same sync
  gets the library's status and keeps its episode and position.
- WeTrakr: a rewatch Spool never sent is now looked up in WeTrakr's
  history before it goes, with the same one-to-one pairing as "Check
  again" (the same time, within the hour, the same day). Already there,
  for example from an imported Spool export with other times: marked as
  already on WeTrakr and not sent. Unconfirmed watches take part in the
  pairing too. New watches (after the last send) still go out by
  themselves. An older one WeTrakr's history can't settle - no play of
  that movie or episode though Spool sent it, or older than anything in
  the history - is not sent and is listed as unclear on the rewatch page.
  The history is read once a run at most, and only when there are
  rewatches to send. If it can't be read in full, the rewatches wait for
  the next run; a daily limit pauses the run as before, and a refused
  WeTrakr sign-in fails it.
- WeTrakr: the automatic check after a send only looks at rewatches no
  check has seen yet, so missing and unclear ones no longer cause a
  history read after every send (0.220.1 did).
- WeTrakr rewatch page: the send button also sits above a long list of
  missing rewatches, the page says how many go with the next send after
  your go-ahead, and long titles stay on one line on phones.
- Nuvio: a scheduled run signs in to Nuvio once for all its parts
  (reading, sending history, sending the Watchlist) instead of once per
  part. Each part still checks that the sign-in and the go-ahead are the
  ones you reviewed.
- Sentry: reports no longer contain email addresses. The Nuvio
  connection's name no longer includes its email, and Spool hides
  anything that looks like an email (and values stored under email
  names) before a report leaves the server. The secret tokens in calendar
  feed and Wrapped image links are hidden in logs and reports too.

### Tests
- New: `tests_home_0221` (the row has every item, Mark watched in either
  place) and `tests_logs_0221` (one line per sync).
- Changed for the new behaviour: `DashboardHeroCarousel0213Tests` now
  expects the row to include the first slide's item, and the phone test
  `test_continue_watching_has_the_hero_show_only_for_phones` now checks
  that no tile is hidden. The Watchlist send failure test looks its log
  row up as "list" (the Watchlist part's own kind) instead of "push".
- Changed: `tests_home_0221` sets each show's last activity so shows made
  in the same instant can't tie. The 0.220.1 Nuvio test of a Watchlist
  break looks its log row up as "list".
- New: `tests_wetrakr_before_send_0221` (the history check before a
  rewatch is sent, including Logan: three watches never sent and three
  imported plays at other times stay three; the review page's new lines)
  and `tests_nuvio_session_0221` (one sign-in per run, and the checks that
  still run for each part). Sentry tests for emails in any form and
  for path tokens.
- Changed: `WetrakrPushOptionTaskTests` gives the history read a WeTrakr
  history holding the first watch's play (so its rewatches go as before),
  since the read now happens before rewatches are sent; its interrupted
  rewatch is a day after that play (at the same second it would count as
  already there).

### Migrations
- Add-only: 0112 (the On hold choice for a show's status) and 0113
  (`NuvioConnection.get_library`, `library_seen`). Existing data isn't
  changed.

## [0.220.1] - 2027-01-01

Fixes for sending to Nuvio and WeTrakr, found with real accounts.

### Fixed
- Nuvio: **Send Watchlist** (and sending history) no longer fails with
  "Expecting value: line 1 column 1 (char 0)". Nuvio answers a send with an
  empty body, which now counts as a success. A read with an empty answer is
  still an error. What an earlier send delivered while it was logged as
  failed (the Watchlist titles did arrive) is found in Nuvio on the next run
  and remembered as sent, so nothing is sent twice.
- Nuvio: Spool is gentler with Nuvio, which publishes no limits. It leaves a
  short pause between pages and batches, and runs one Nuvio job at a time
  per Nuvio account. When Nuvio answers "too many requests", Spool stops,
  waits as long as Nuvio asks (at least 15 minutes) and then carries on once
  from where it stopped, without retrying in a loop. Logs and the Nuvio card
  say "Nuvio asked for a break, Spool carries on later" instead of showing an
  error. A send that was put off is dropped if its go-ahead changed
  meanwhile. Opening a preview twice in a row reads Nuvio only once (for a
  few minutes; a send always reads it afresh), and a preview waits its turn
  while another Nuvio job for the account runs. The first import from Nuvio
  takes a break the same way instead of failing.
- Nuvio: sending only goes ahead for the Nuvio account and profile you
  reviewed. If you sign in again (another account or profile) while a
  preview is open or a send is on its way, or turn the send off meanwhile,
  nothing is sent with the old go-ahead: the confirm asks you to review
  again, and a send already running stops with the reason in Logs.
- WeTrakr: a send's answer now settles rewatches by its counts too: all
  added counts as sent; all "existing", or an "Already added!" error, counts
  as already there. A mix stays not confirmed.
- WeTrakr: rewatches WeTrakr's answer didn't confirm (all of them in
  0.220.0, as the answer names only a play id) are now looked up in
  WeTrakr's own history a little after a send. Spool's watches of a title
  are paired one to one with WeTrakr's plays of it (three watches need three
  plays): the same second first, then the closest within the hour, then the
  closest on the same day. Each of these counts as already there and is
  never sent again, so plays imported into WeTrakr from a Spool export with
  other times are not added a second time. A missing one (the movie or
  episode is on WeTrakr, not on that day; the whole history read; the send a
  few minutes old) is never sent by itself, also not by the scheduled run:
  **See them** on the card shows how many are already there, missing and
  unclear, with the titles, and **Send the N missing** sends exactly the
  missing ones that page showed. Anything Spool can't tell is listed as
  unclear and never sent by itself. The rewatches 0.220.0 left unconfirmed
  are settled this way without being sent again first. The check reads
  compact history pages (5,000 plays a request) and counts them against the
  daily limit; if it can't read the whole history, nothing changes. "Retry
  anyway", which could count a rewatch twice, is replaced by **Check
  again**. Spool logs only the field names of WeTrakr's answer, never its
  values.

### Tests
- New: `tests_nuvio_gentle_0220_1` (empty answers, breaks, one job per
  account, pauses, kept previews), `tests_nuvio_consent_0221` (the reviewed
  sign-in) and `tests_wetrakr_rewatch_check_0220_1` (the history check).
- The fake Nuvio answers sends with an empty body and can answer "too many
  requests".
- Changed: the Nuvio confirm tests post the preview's new hidden `seen`
  field, as the page does, and expect it in the dispatched send. Three
  "Retry anyway" tests now test "Check again": a rewatch that isn't in
  WeTrakr's history is sent only after the go-ahead, the card and the
  preview show Check again, and Check again starts the check without
  sending anything.
- `tests_wetrakr_rewatch_check_0220_1` includes the Logan case (three watches
  in Spool, three plays imported on the same days at other times: still
  three after a check and a send), the hour and day steps, one-to-one
  pairing, the answer's counts, and the review page with its go-ahead.

## [0.220.0] - 2027-01-01

Spool can now send to Nuvio, not only read from it. Sending is per person
and off until that person turns it on and confirms a preview. Nothing in
Nuvio is ever removed or changed. Also a tidier WeTrakr row in Connected
apps.

### Added
- **Send history to Nuvio** (Settings > Connected apps > Nuvio). A preview
  first shows how many movies and episodes the Nuvio profile is missing,
  what is there already and what can't be matched. Nothing is sent until
  you press Send. Watches go with their own dates, once each, and a watch
  that came from Nuvio is never sent back. Anything that fails is listed
  in Logs, and the send can be run again.
- **Send from Spool** and **Both ways** in Nuvio's direction setting.
  After you confirm the send preview, new watches go to Nuvio on the sync
  schedule. Both ways reads from Nuvio first, so nothing goes in a circle.
- **Send Watchlist**: after a preview, Watchlist titles the Nuvio library
  doesn't have are added as Plan to Watch. Titles already in the library
  keep their status, and a title you remove in Nuvio isn't added back.
  Your other lists stay in Spool.

### Changed
- Signing in to Nuvio again asks for the send preview again, because it
  may be another Nuvio account or profile. If it is, or if you disconnect,
  Spool forgets what it sent, so sends reach the new one.
- The WeTrakr row in Connected apps looks like the other services: logo,
  name, text and Connect. The redirect sign-in is now "Use the other way"
  inside the sign-in panel, next to the code's help text or next to
  Try again. Choosing it cancels the code and shows WeTrakr's approval
  link (and its code box) in the same place, so only one way is ever
  shown, and Cancel goes back to the plain row. The same goes for
  Connect again on a signed-out card.

- Clearer words around sending: the send preview shows two numbers
  ("15 movies" and "70 episodes from 1 show"); the Nuvio card shows the
  account as "email, Profile 1"; and a Nuvio or WeTrakr connection that
  only sends says "Send new watches" instead of "Check for new activity".
- Logs says what a send or sync did ("Sent 3 items", "Nothing new to
  send", "Nothing new to import") instead of "Done".

### Fixed
- A connection that only sends showed "Never synced" even after a send.
  It now says "Last sent ..." (or "Nothing sent yet").
- Under a minute ago now reads "just now", not "0 minutes ago", on the
  Connected apps cards.
- When WeTrakr refuses a sign-in code, Logs now shows WeTrakr's own error
  name and message instead of only "400 Bad Request". The code, tokens
  and the app secret are never written there.

### Tests
- New tests for the send wording (`SendTextFixesTests`). No existing test
  was changed for it.
- Two tests were changed because the redirect link left the plain row:
  `WetrakrConnectNewTabTests` now checks that WeTrakr's approval link
  opens in a new tab from the sign-in panel, and
  `test_the_paste_box_goes_away_when_the_redirect_uri_is_cleared_or_cancelled`
  now checks that the code box stays gone after the Redirect URI changes
  and after Cancel. The old backup-link checks in the SPL-63 tests were
  replaced by new ones for "Use the other way" and the refused-code log.

### Migrations
- Add-only: 0110 (`NuvioConnection.push_confirmed_at`, `last_pushed_at`)
  and 0111 (`NuvioConnection.send_watchlist`, `watchlist_confirmed_at`).
  Existing data isn't changed.

## [0.219.5] - 2027-01-01

**What was wrong:** connecting WeTrakr couldn't be finished. WeTrakr showed
a code to paste into Spool, but the box for it only appeared after
reloading the Connected apps page.

### Fixed
- **Connect** for WeTrakr now uses WeTrakr's device sign-in: Spool shows a
  short code and an **Open WeTrakr** button with the code filled in. Press
  Allow there and Spool finishes by itself, with nothing to paste. An
  expired or denied code, or too many tries, says so and offers
  **Try again**. It needs no redirect address, so it also works on a home
  network.
- The old way stays as a backup, and its code box shows as soon as you
  open WeTrakr, without a reload.
- A WeTrakr connection made this way keeps working after its first token
  refresh. If WeTrakr refuses a refresh, the card says "Signed out" with
  **Connect again**, and you get one notification.
- People already connected notice no change. No migration.

## [0.219.4] - 2027-01-01

**What was wrong in 0.219.3:** the new share picture read only its own
options. Someone who had turned off "Top 3 shows and movies" or the
"Movies, TV and anime split" for the old image got the number one, the
favourites and the hours back on recaps made for them. With "Number one"
off, the background was still the number one's backdrop. Changing an
option while a picture was being made could hand out the picture made
for the older choices.

### Fixed
- Options saved for the old image count for the new picture: top titles
  hides the number one and the other favourites, the split hides hours
  and titles. Settings, Wrapped shows them that way.
- With "Number one" off the picture has no backdrop.
- A picture made for older choices is never kept or shared after the
  choices change; press the button again.
- Stats: a bar for 0 (an hour, a day, a rating or a decade with
  nothing in it) no longer shows a small stub. It is still there for
  screen readers, and a small value above 0 keeps its 3px.
- History: removing a play on the last day at the bottom of the page no
  longer moves the page under you (the browser's scroll anchoring could
  shift it when that day was redrawn).

### Tests
- Some tests assumed it wasn't early January or between 01:00 and 02:00:
  they now set up their plays for any date and hour and check the same
  things as before. Home's live-update check now waits for a tile that
  loads when it comes into view, as a person scrolling would.
- The Wrapped recap task test gives the task its date directly; it had
  made a real recap on the 1st of a month.

## [0.219.3] - 2026-12-31

### Added
- Wrapped story: "Play your year" (or month) on the Wrapped page opens one
  fact per card, full screen on phones and an upright card on a computer.
  Up to 10 cards for a year or all time, 6 for a month; a card without
  data is left out. It goes on by itself after 6 seconds; tap or arrow
  keys move, hold or space pauses, swipe down, X, Escape or the back
  button close it. With reduced motion it doesn't move or go on by
  itself. Screen readers get the whole story as text.
- Share popup: size (portrait, square, story), what to show on the
  picture, a live preview, Copy and Download, and the phone's own share
  menu where the browser has one.

### Changed
- The share picture is new: the number one's backdrop, the year very big,
  and a few large texts. The options in Settings, Wrapped are the
  picture's own now (my name, hours and titles, number one, other
  favourites, personality, longest streak).
- Pictures made before this version stay in Saved recaps and can be made
  again. Nothing is made, posted or shared until you press a button;
  Discord still needs its own switch.

## [0.219.2] - 2026-12-31

**What was wrong in 0.219.1:** its fix decided who had agreed to Discord
partly by how long ago 0.219.0 had been installed, and on a server already
on 0.219.0 it turned recaps back on for people who had just turned them
off. A server that installed 0.219.0 and 0.219.1 within half an hour could
still post to Discord for people who had never agreed.

### Fixed
- Who agreed to Discord is now read before anything changes, never
  guessed. Updating from 0.218.0 or earlier: Discord stays on only where
  recaps were on and a webhook was saved.
- Already on 0.219.0 or 0.219.1: "Post my recaps to Discord" is off for
  everybody until each person turns it on in Settings, Wrapped, and
  recaps stay exactly as each person left them.

## [0.219.1] - 2026-12-31

**What was wrong in 0.219.0:** turning recaps on for everybody also turned
them on for people who had recaps off but a Discord webhook saved. Their
recaps would have been posted to Discord from January 1, although they had
never agreed to that. Please update from 0.219.0 to 0.219.1 before
January 1, 09:00.

### Fixed
- Recaps being on now means the Wrapped page, the bell and push only.
  Posting to Discord has its own switch in Settings, Wrapped ("Post my
  recaps to Discord"), off until you turn it on. It starts on only where
  you had agreed before: recaps on with a webhook saved, or, on a server
  already on 0.219.0, a recap that was really posted to Discord before
  that update. Saving a webhook alone posts nothing.

## [0.219.0] - 2026-12-31

Wrapped, part 1 of 2: the numbers, one page for Month, Year and All time,
and the "ready" notification. The story and the new share pictures come
in 0.219.1; until then Share makes today's pictures.

### Changed
- **One Wrapped page** with Month, Year and All time tabs, a period
  picker and Share: the number one title's backdrop, hours, episodes,
  movies and days in a row, the year week by week (days for a month, years
  for all time) with the type split, your favourites (shows by time,
  movies by how often), what stood out, your household, taste, badges.
  A section with nothing to say is left out. Show Trends, Movie Trends, the
  world map and the watching heatmap are gone from Wrapped (the heatmap
  stays on Stats). Old Year in Review links open the year; saved recaps
  are a row at the bottom with "Make it again".
- **Recaps are on for everybody** (new profiles, and once for existing
  ones); the switch stays in Settings, Wrapped. They come on the 1st at
  09:00 in your time zone ("Your December is ready", and on January 1
  "Your 2026 is ready") with the number one title's poster, at most one
  per month and one per year, none for a month without a watch. No more
  separate Year in Review. December 2026 and 2026 are made again once with
  the new numbers, with one notification.
- **Numbers**: levels use the 100-level scale ("From level 41 to 63");
  All time counts every badge tier, a month or year only the dated ones.
  Every country and studio of a title counts, and totals are real. "Least
  watched" is gone. All time says "Watching since 2017". The longest
  streak is one function for Wrapped, Stats and the badge, in your own
  time zone. Plays with an unknown time don't count for your time or the
  binge.

### Fixed
- The streak badge counted days in the server's zone (UTC on most
  servers), so late-night plays could join days that weren't in a row.
- Wrapped pages load faster: each title is read once instead of once per
  play (0.8 s to 0.14 s at 10,000 plays), and periods are cached.

## [0.218.0] - 2026-12-31

Phones, part 3 of 3 (below 64rem). Computers look and work as before.

### Changed
- **History on phones**: type, year and search in one row above the
  heatmap (search is a button that opens the field). The year picks the
  heatmap's year; the heatmap keeps its size, holds the whole year and
  opens at the current month (a past year at December), scrolling back to
  January. Days come in parts with "Load more" instead of page numbers.
- **Lists on phones**: your Watchlist on top with its posters, then every
  other list as a small row with three overlapping posters, its name, the
  number of titles and whether it's shared or private. "All, Mine,
  Shared" is a dropdown next to Sort. For the server's owner, "Feature on
  Dashboard" is now also in a shared list's own "…" menu (on phones and
  computers), since the small rows don't have that button.
- **Stats on phones**: one section at a time, picked from the dropdown,
  each at its own address (`?section=when`), so Back goes to the previous
  section. Only that section is worked out. On a computer a section
  address opens the whole page at that section.
- **Badges on phones**: the level, then Almost there, then the categories
  as a dropdown that stays at the top, then the badges two a row.

### Fixed
- Activity on phones: the overlapping posters of "added N titles to …"
  covered the text next to them.
- On phones, a row turned into a dropdown could leave its old dropdown
  behind when the row was replaced (Badges' categories after picking one).

## [0.217.0] - 2026-12-30

Phones, part 2 of 3 (below 64rem). Computers look and work as before.

### Changed
- **Home on phones** leaves out "On this day", "Featured lists" and
  "Because you finished" and doesn't load them. Continue watching leaves
  out the show that's in the hero right now. Featured lists now loads on
  its own on computers too, so Home itself loads a little less.
- **Show page on phones**: the seasons are one dropdown that opens a sheet
  with each season's poster, name and how much you've watched. An episode
  shows its picture, whole name, date and length and a large check button,
  without the description. The whole season shows at once, no "Show all".
- **Movie page on phones**: "Your rating" and "Where to watch" come right
  after the buttons, before the cast, and the line between the director
  and the cast is gone.
- **Movies, TV and Anime on phones**: a lower hero with small dots instead
  of the row of posters; one row of buttons (type, category, filters);
  every filter, sort included, in one sheet whose button says how many
  titles it would show ("Show 214 movies") when that helps: without
  filters, above 1,000, or while Hide is on for watched or watchlisted
  titles (TMDB doesn't know what you've watched) it just says "Show
  movies"; under each poster only the year
  and the score, never cut off; "Load more" instead of pages, always in
  full rows (three across on a phone; on a tablet, 640 to 1023px, as many
  as fit at about 150 to 180px); and after opening a title and going back you're at
  the same place, with the same titles loaded.

### Fixed
- **Levels and badges of other profiles** follow one rule everywhere: you
  see them only when that profile shares its activity and shows its
  badges. This covers the Household menu and sheet, the small level badge
  on avatars, person popups, the feed, compare, leaderboards and badge
  holders, notifications and the API. You always see your own. A hidden
  level is simply left out, and another profile's hidden badges page is
  "not found" instead of a "keeps their badges private" note.
- On phones, a title's row of tabs could cut off its last tab ("Age
  rat…") instead of moving it into "More".
- Movies, TV and Anime: an untouched rating slider (0 to 10) no longer
  counts as a filter in the number on the Filters button, and no longer
  shows a "Rating 0–10" chip.
- `scripts\test.ps1` finds the main checkout's Python environment from a
  git worktree too, and fails with a clear message instead of reporting
  success when it can't run the browser tests.

## [0.216.0] - 2026-12-30

Phones, part 1 of 3 (below 64rem, where the bottom bar shows). Computers
look and work as before.

### Changed
- **One bottom sheet for every menu on phones**: filters, sort, year,
  Watched, ratings, Add to list, dates, person popups, Household, You and
  badge popups. It has a handle and closes by swiping down, tapping
  outside, Escape or Back (Back closes the sheet and stays on the page).
  It covers the bottom bar, is at most 85% of the screen high, scrolls
  inside, keeps the page behind still, stays above the keyboard, and moves
  focus in and back to its button. Screen readers hear a dialog.
- **Bottom bar**: Home, Browse, Search, Household, You. One item is lit,
  also while Search or a sheet is open, and the bar is more solid. The
  bell, with its number, moved to the top right.
- **You**: your profile and level, then Calendar, Lists, History, Stats,
  Badges and Wrapped, then Settings and Sign out. Household is its own
  item now.
- **Household** (new sheet): everyone else with what they did last and
  their level, plus "See household activity".
- **Search** opens its own full screen with results while you type, "In
  your library" first, then "More titles".
- Rows of tabs and filters no longer scroll sideways: when they don't fit
  they become a dropdown, and a title's tabs show what fits plus "More".
  Rows that do scroll (posters, cast, Continue watching, the heatmap)
  fade softly at the edge that has more.
- Everything tappable is at least 44px high and wide. Links inside a
  sentence (the footer's) keep their size.

### Fixed
- Typing in search on a phone showed nothing until Enter: the phone's bar
  was a plain form with no live results.
- At 390px the Stats "Compare with" picker opened 29px off the left edge,
  and menus on Lists, a list, History, Stats and Activity opened down
  into the bottom bar.

## [0.215.3] - 2026-12-30

### Changed
- Publishing: a version's image is built once. A push whose `VERSION` is
  already published stops before building, so it can't replace a released
  image or move `:latest`; if the registry doesn't answer clearly, it
  stops too. A push that only changes tests builds nothing, like one that
  only changes the docs.

### Added
- "Finish a release (by hand)" workflow, for a release that stopped
  halfway: points `:latest` at the version's existing image (same digest,
  nothing built) and can post it to Discord. Steps in docs/MAINTENANCE.md.

### Fixed
- A test's fake TMDB matched image addresses by prefix (CodeQL alert #27);
  it now compares the host exactly. Tests only.

## [0.215.2] - 2026-12-30

### Changed
- **Badges: rare tiers no longer give extra XP.** A tier used to pay 1.5x
  when under a quarter of the household held it, so a big household
  levelled up much faster than someone alone. How rare a tier is still
  shows on the badge. Everyone's XP is recounted once during the update
  (migration 0107), quietly: no popups, notifications or feed posts.
  Badges, tiers and pinned badges all stay, even above the new level's pin
  limit. People whose level went down see one note on the badges page.

### Added
- **One Pace from the OnePacerr community list.** TMDB no longer has One
  Pace (tv/336584), so its episodes now come from the community list
  (eltharynd/one-pace-api): an arc is a season, the specials are season 0
  and don't count for progress. Seasons, marking episodes, Up next,
  progress, the calendar and badges work as for any show. The list is
  saved in the database and refreshed every night while somebody has the
  show; if it can't be fetched or its format changes, the old episodes
  stay and the log says why. Only numbers, names, descriptions and dates
  are read. The page says "Not on TMDB" and names the list, also in the
  footer. Watched episodes the list doesn't have, or names differently,
  are never deleted: they are listed in the log and in Settings >
  Maintenance. Built as a small list of other sources, so another show
  can be added later.

### Fixed
- A show without a known episode count (One Pace) said "Watching" on its
  page but "You: Finished" in the Household tile. Both now use one rule:
  with an unknown total, the status you set.
- Server > Integrations' "Clear" now also clears a key the current secret
  key can't read.
- Mark as watched > Other date on an episode cut the date off. The popover
  is as wide as the title's, and the time moves under the date when both
  don't fit.

## [0.215.1] - 2026-12-29

### Security: check your secret key if you used setup.ps1
- **Who is affected:** installs set up with `setup.ps1` in Windows
  PowerShell 5.1 (the PowerShell built into Windows). It wrote a
  `DJANGO_SECRET_KEY` and a `DB_PASSWORD` made only of zeros: the random
  function it used exists only in PowerShell 7, and the error didn't stop
  the script. `setup.sh`, PowerShell 7 and a `.env` written by hand are not
  affected.
- **How to check:** after this update Spool shows the owner a warning at
  the top of every page, and the log says so at every start. Or run
  `Select-String -Path .env -Pattern '^(DJANGO_SECRET_KEY|DB_PASSWORD)=0+$'`
  next to your `.env`: no output means you're fine.
- **How to fix:** follow docs/MAINTENANCE.md, "Replacing a weak secret key
  or database password": after this update, back up the database, set a new database
  password, move the old key to `OLD_SECRET_KEY` and put a new
  `DJANGO_SECRET_KEY` under it, restart, then delete the `OLD_SECRET_KEY`
  line when Spool says so. Everyone is signed out once; two-factor sign-in
  keeps working, and so do the connected services and saved keys. If Spool
  could be reached from the internet, also change passwords and reconnect
  the connected services.

### Added
- `OLD_SECRET_KEY`: changing `DJANGO_SECRET_KEY` no longer loses the saved
  tokens and keys. Spool reads them with the old key and re-encrypts them
  with the new one right after the database update at startup, before the
  web server, worker and scheduler use them (all in one transaction, safe
  to run again or to stop halfway; also `manage.py reencrypt_secrets`).
  The old key is only used for that, never for sign-ins or links. When
  everything is converted, the owner is told to delete the line.
- A warning for the owner, at the top of every page and in the log, while
  `DJANGO_SECRET_KEY` or the database password is only zeros, with a link
  to the steps. Spool keeps running.
- `setup.sh` and `setup.ps1` check the secret key, database password and
  admin password before they write `.env`, and stop without writing it if
  one is empty or only zeros.

### Changed
- A title TMDB removed now shows its saved poster everywhere, not only on
  its own page: in lists, History, Home and the rest. TMDB may delete the
  picture too. When the title is back on TMDB, or moves to a new TMDB id,
  TMDB's poster is used again. Titles removed before this update switch
  in the next nightly run. Nothing changes for titles without saved
  pictures (the "Keep a copy" setting off).
- `setup.sh` and `setup.ps1` write a random admin password into a new
  `.env` instead of leaving `changeme`, and show it once at the end. An
  existing `.env` is still never changed.
- A push that only changes `docs/` or `README.md` no longer builds and
  publishes a Docker image.

### Fixed
- `setup.ps1` makes random values in a way that works in Windows PowerShell
  5.1 and PowerShell 7, and stops on any error.
- A saved token or key the secret key can't read (the key changed without
  `OLD_SECRET_KEY`) no longer breaks every page with an error. It counts as
  not set, is logged and listed for the owner by name only, and is never
  deleted or overwritten unless a new value is entered, so adding the right
  `OLD_SECRET_KEY` later brings it back. Browser notifications pause in
  that case instead of making a new push key.

## [0.215.0] - 2026-12-29

### Added
- Titles TMDB removes keep working. With Settings > Server > Integrations
  > "Keep a copy of titles in case TMDB removes them" on (off by default),
  Spool keeps a compressed copy of TMDB's details, seasons and episodes
  for everything watched, being watched or on a list. It is made mostly
  from what Spool loads anyway; missing seasons are asked for in the
  background, a few per request, below TMDB's limit. Airing shows are
  refreshed nightly, everything else at least every 5 months; a copy goes
  when nobody tracks the title.
- Spool notices a removed title: only TMDB's own 404, on two different
  days (never an outage, a timeout, a wrong key or a rate limit). It then
  looks once for the title under its IMDb id and switches to it when TMDB
  lists exactly one; a new id that is already in Spool is shown to the
  owner instead of merged. Removed titles are looked at again every 30
  days. One entry in Settings > Logs, and one notification ("Titles
  removed from TMDB") for people watching it or with it on a list.
- A removed title's page, episode list, marking, progress, Up next,
  ratings, lists and badges work from the copy, with a quiet "No longer
  on TMDB" label (hover or tap for the date of the copy) and a "Saved
  copy" row in Details. Its pictures are saved on the server. Similar
  titles, where to watch and the ratings refresh are left out. When TMDB
  is down and nothing is cached, pages use the copy too, without a label.
- A removed title without a copy shows what Spool has (name, poster, year,
  genres, cast, seasons, watched episodes); its episode list comes from
  TVmaze, Tenrai or AniList on an exact id match, and an "Add episode"
  action adds one by hand.
- Settings > Maintenance lists removed titles with "Look again" and "Use
  another TMDB entry".


### Added
- Badges go up to tier 10 and levels up to 100. 81 badges in ten
  categories: 69 with tiers (Milestones, Movies, TV shows, Anime, People,
  Genres, Discovery, Habits, Household) and 12 one-offs, five of them
  hidden until you earn them. XP per tier is 5, 10, 20, 40, 80, 120, 170,
  230, 300 and 400 (half for genre badges, 50 for a one-off); the rare
  bonus stays. Rims go bronze, silver, gold, platinum, diamond.
- 100 levels in ten ranks (Newcomer to Legend); you can pin your rank
  number + 2 badges, up to 10. The level medal takes the rank's colour.
- The six Milestones (Member, Screen time, Projectionist, Credits roll,
  Streak keeper, Globetrotter) get a new name and colour with every tier.
- A new Badges page (mockup 58): your level and the categories on the
  left, each category on its own address, Almost there, a Sort menu and a
  How it works popup. A badge's popup shows all ten tiers (mockup 59). On
  phones the categories are a sticky row you can swipe and the popup is a
  bottom sheet.
- Title details for the badges: every country, studio and director of a
  title, its original language, its collection and its season totals,
  filled in by a background task in small batches (after an update, after
  an import and nightly, below TMDB's limit). Titles TMDB no longer has
  are skipped and tried again after 30 days. Progress is in Settings,
  Maintenance.

### Changed
- Existing badges are recounted once, quietly: no popups, notifications,
  level-ups or feed posts. Your badges and XP are all kept, and the old
  29 badges keep their first five goals. A one-time message on the Badges
  page says so.
- Level-ups from before keep their rank name in the activity feed.
- Imported plays with no time of day no longer count for Night owl,
  Matinee, Early bird, Sunrise to sunset or Midnight reel. Tiers already
  earned stay.
- Wrapped, the stats page and the API count every director of a
  co-directed movie, not only the first.

## [0.213.1] - 2026-12-29

### Changed
- The blur behind the top bar now shows even when the computer is set to
  reduce transparency (on Windows: Transparency effects off), the same way
  the Animations switch wins over the system's reduced motion. Before, that
  setting turned the bar into a solid band.

## [0.213.0] - 2026-12-28

### Added
- Movies, TV shows and Anime show up to 8 posters in a row (mockup 55):
  8 when each can be at least 148px wide, fewer on smaller windows, 3 on
  phones. 40 titles a page (was 35), titles 14px on up to two lines.
- Home's hero turns through your five newest Continue watching items
  (every 8 seconds; it stops while the pointer or keyboard focus is on
  it, and the dashes at the bottom right pick one). An item without wide
  artwork is skipped, so a first show without a picture no longer hides
  the hero.
- Home's hero shows the title's logo, like the title page, when there is
  one. Every logo is scaled to fill the same box, so a small logo file
  reads as big as a large one. A show that was only watched or synced,
  never opened in Spool, has its logo fetched from Home (once).
- New buttons on every poster (mockup 54) on Home, Discover, Search and
  lists, also for titles you don't track yet. They size with the poster,
  not the window: from 190px a light "Mark watched" pill with a check and
  a round list button, from 148px the same a bit smaller without the
  check, below that two round icon buttons. Watched shows a dark pill with
  a green check ("Watched", "Watched 3×"), Watching a blue play; the list
  button turns amber on a list ("On 2 lists"). A movie that isn't out yet
  and that you haven't watched offers only "Add to list" (or "On 1 list")
  over the full width. The corner mark hides while the buttons show, every
  tap area is at least 44px, icon-only buttons are named by a tooltip, and
  a change shows at once and keeps the button's size.
- A trending row in the hero of Movies, TV shows and Anime (mockup 56):
  bottom right, the posters of all slides, the current one twice as wide
  with a white line that fills up until the next slide. Point at a poster
  to see its name and place, and after a moment the hero changes to it
  (crossing the row quickly changes nothing); click to pick one, click
  the current one to open it. Arrow keys move between them. On phones
  and tablets the row sits below the buttons and swipes sideways. It
  replaces the "#1 trending this week" label, the big poster and the
  dashes.
- The hero's buttons are the title page's round ones: watched (green when
  watched, blue play when watching, none for a movie not out yet), list
  (amber when on a list), and the trailer. A change shows at once in the
  hero and on the same title in the grid below, and the other way round.
- Episodes without a picture (mockup 57): instead of an empty grey
  box, the tile shows the show's wide picture, blurred and dimmed. An
  episode that isn't out yet has its air date on it ("Mar" over a big
  "14", "Mar 2028" when it is 11 or more months away); any other shows
  its number. Same on the title page's episode list, the previous / next
  cards and the grid on an episode page; a show without a wide picture
  keeps the plain grey tile, with the same text. The row then says
  "In 3 days" (or "No date yet") instead of repeating the date.

### Fixed
- Marking a Watchlist movie watched takes it off the Watchlist, and its
  poster's list button now says so at once ("On 1 list" or "Add to
  list"), without a reload.
- On phones, a tap somewhere else now hides a poster's buttons; before,
  the tapped poster kept them because it still had focus.
- The orange loading bar at the top runs only for what you start (a click,
  a form, a page): no longer when the pointer passes over Discover or
  Activity, when a page loads its own parts after it arrives, or for the
  regular background refreshes (that last check had been broken).
- Discover no longer hides a last row that isn't full: those titles
  showed up on no page at all (5 of 35 on every page with 6 in a row).
- Discover with several decades picked no longer skips titles between
  pages (each decade sent a whole page and only one page's worth was
  kept).

### Changed
- The top bar no longer turns into a solid band when you scroll. A soft
  blur of the page behind it (strongest at the top, fading out about
  80px below the bar, no line) comes in as you scroll: over the first
  260px on pages with a big picture, 64px elsewhere, and goes the same
  way back. Title tabs pinned under the bar sit on the same blur. With
  "Reduce transparency" (Windows: Transparency effects off) the bar
  takes the solid page colour as before; on very short windows there is
  no blur.
- The top bar: the hover fill glides from item to item as you move along
  it, and on a new page the current page's fill slides over from the item
  you came from (Animations on; off, they just move). The Movies, TV shows
  and Anime hero and Home's hero cross-fade their slides more slowly
  (600 ms, was 180 ms).
- The Animations switch (Settings > Appearance) now decides on its own:
  turned on, the animations play even when the computer or phone is set
  to reduce motion. Turned off (the default), nothing moves, as before.
- The menus of the poster buttons open in the browser's top layer, so a
  scrolling row or the next poster never cuts them off.
- Continue watching cards, the Discover list layout and the person
  page's table keep their own buttons.
- Home's hero is taller on wide screens (50rem, was 43rem), and its
  picture runs on behind the Continue watching row, fading into the page
  on a smooth curve, so where it ends no longer shows as a line.
- Movies, TV and Anime: on wide screens the hero picture runs on further
  below the hero, behind the toolbar and the top of the posters, so its
  bottom edge no longer shows, and it fades out on the same smooth curve. On very wide screens it is no longer cut
  to a thin, zoomed-in band: it keeps its whole height on the right and
  fades out to the left.
- The SPOOL wordmark in the top bar is smaller on desktop (36.6px, was
  43px).
- Discover's posters use a file sized for the tile's real width (sharp
  on wide windows, no bigger than needed); the first row loads at once.
- Faster Up Next and recommendations: the two lookups of "titles this
  profile watched" no longer join every play and remove the duplicates
  afterwards (about 40 ms each on a real database). Same results.
- The hero loads only its first picture with the page; the next one
  loads a slide ahead (or at once when you point at its poster), and the
  old picture stays until the new one is there. The slides stop while
  the pointer or focus is in the hero, while the tab is hidden and while
  one of its menus is open.
- Discover looks up what you watched, how often and what you finished
  in the same query that finds the titles (was four queries, about 1.5 ms
  less per page), and the poster buttons' icons are drawn once and reused.

## [0.212.1] - 2026-12-27

### Changed
- History's single tiles (one episode or a movie) match the episode
  groups: the title sits right below the poster, level with the group
  titles next to it, and the "..." menu moved to the bottom row, right of
  the time. Your rating moved onto the poster. In someone else's History
  there is no "..." at all.
- Remove from history on a single tile no longer asks first: the tile goes
  at once, with Undo, which brings back the same play with its date and
  source.

### Removed
- The old addresses for removing one episode of a group and a whole group
  (`history/delete-episode/`, `history/delete-group/`), unused since
  0.212.0. History's groups and single tiles now both remove through
  `history/group/remove/`; selecting several keeps its own.

## [0.212.0] - 2026-12-27

### Changed
- History's episode groups: the tile says which episodes it holds
  ("S1E4 to E7, 1h 36m", or "S1E4, E6, E9 and 2 more" when some are
  missing) and has a "4 episodes" button ("4 plays" when an episode is in
  it twice) instead of "4x" on the poster and the "..." menu.
- The button opens the episodes inside the day, right below the row of
  posters: picture, name, episode and time, in the order you watched them,
  each one linking to its episode page. 8 first, then the rest; a whole
  show marked at once loads 40 at a time. One panel is open at a time, and
  Escape closes it. In someone else's History there is nothing to remove,
  and episodes you haven't seen yet keep the spoiler blur.
- The panel loads when you open it, with the names and pictures Spool
  already has; it never waits for TMDB, and what's missing appears
  afterwards.

### Added
- Remove one episode from a group without a question first, with Undo,
  which brings back the same play with its date and source. "Remove all"
  still asks first, and also offers Undo for up to 100 plays.

### Fixed
- The title page's "Show more" under Your history could skip a play after
  one was removed, and plays with the exact same time could come in a
  different order on each page. It now continues from the last play shown.
- History lists plays with the exact same time (a whole season marked at
  once) in one fixed order.

## [0.211.0] - 2026-12-26

### Changed
- Everything updates right away. After marking, watching again, removing a
  play, a season or a whole show, dropping, resuming, deleting in History,
  rating, lists and Undo, every part of the page that shows it refreshes
  itself: season posters and counts, Activity, the Household tile, the
  progress and the hero. Parts in a closed tab refresh when you open it.
  The episode page and the best match in Search no longer reload the
  whole page, and a page brought back with the Back button refreshes its
  data if something changed since.
- Instant buttons: marking one episode or movie, watch again, remove last,
  rating, clear rating, lists and notifications read change at the click,
  before the server answers. Totals that need the server follow.
- Clicks never wait for TMDB: what isn't cached yet (an episode's name,
  the next episode's dates) is filled in afterwards. "On release date"
  may still wait for the date.
- Calm transitions: one set of times (120 ms buttons, 180 ms menus and
  tiles, 220 ms sheets), fades only, and no click waits for a fade. Season
  changes keep the old season until the new one is there and grey it only
  after 300 ms. With "Interface animations" off or reduced motion on,
  nothing moves and nothing waits.
- The web server now runs 8 threads per worker by default instead of 2
  (`GUNICORN_THREADS`, still adjustable). Browsers open spare connections
  that send nothing, and with 2 threads these could make the first click
  after opening a page wait 5 to 10 seconds on installs without a reverse
  proxy in front. **If your own `.env` sets `GUNICORN_THREADS=2`, that
  still wins: change it to 8**, or remove the line to use the new default.
  Each thread may keep one database connection open, so 3 workers use up
  to 24, well below Postgres's default limit of 100.

### Added
- When a save fails or the connection is gone, the page goes back to how
  it was and a toast says "Couldn't save that" with Try again, for every
  action in Spool.
- "Remove last watched" offers Undo, which restores the same play with its
  date. Undo only restores your own play.
- Whole seasons and shows, bulk actions, imports, syncs and settings show
  a working state on the button while they save.

### Fixed
- A double click no longer saves two plays, and fast clicks on several
  episodes are all saved, with an older answer never overwriting a newer
  one.

## [0.210.4] - 2026-12-26

### Security
- sqlparse 0.6.0 → 0.6.1 (GHSA-xmww-55xg-h3vc; also fixes a slow `format()`
  on unclosed quotes). Pillow stays at 13.0.0: no fixed release exists yet for
  GHSA-rr9w-vmjp-9cg9, and Spool doesn't use ImageMath.
- Badges: the sort menu holds plain sort names and the page builds the
  address itself, changing only `sort` (CodeQL js/xss-through-dom).
- Settings: old `?tab=` links redirect to the settings route instead of the
  request path, keeping their other parameters and section (CodeQL
  py/url-redirection). `/profile/?tab=…` and `/admin-dashboard/?tab=…` now
  land on `/settings/?tab=…`, the same page.

### Fixed
- A finished show watched more than once says "Finished 2 times", like movies;
  narrow phones show just "Finished".
- Unmarking a watched movie that isn't out yet shows "Add to list" right away,
  without a reload.

## [0.210.3] - 2026-12-26

### Changed
- Title page buttons (mockup 52): the main button first, then the status
  (shows), then round buttons for Add to list, your rating and the
  trailer. Each round button has a name and a tooltip on hover and on
  keyboard focus. The list button turns amber when the title is on a
  list; once rated, the rating button shows a filled star and your score.
  The trailer button uses the YouTube icon and is left out when there is
  no trailer.
- A show's status button says Watching, Caught up, Finished or Dropped,
  with an arrow to its menu. A show you haven't started offers "Mark S1E1
  watched" (the first season that has aired); a watched movie says
  "Watched" or "Watched 2 times".
- A movie that isn't out yet has "Add to list" as its main button (grey
  "On 1 list" once it is on one), with no Mark watched or rating.
- On phones a show's amber button spans the full width, with the status
  and the round buttons under it; a movie keeps one row.
- The amber line above a title page's name is gone; its text ("New
  episode Sun, Dec 27", "Out Fri, Jan 16", "In cinemas now") ends the row
  with the year and genres.
- Home's hero has no amber line either. For a show, one line above the
  progress bar names the next episode and its length ("S1E4 Final
  Selection  23 min"); the season and length left the row with the year.
- Not-yet-tracked titles: the rating button is greyed out and named "Add
  it first to rate it".
- "Drop this show" says "Your history stays" again, and the two "canon
  only" options say "Skips filler and recaps", in small grey text.

## [0.210.2] - 2026-12-26

### Fixed
- Opening Watched, Add to list or Rate on a title page no longer hides the
  tabs and the top of the tiles under the hero picture. Only the hero's
  text and buttons come forward while a menu is open. The same goes for
  the Home, Movies, TV, Anime, person and error page heroes.
- The top of Home's first tile is no longer under the hero picture when
  only one title is in Continue watching.

### Changed
- The Watched, Add to list and Rate menus (title pages, posters, Discover
  and Home) have a simpler look: one line per option, no icon boxes. Add to
  list shows each list's name with a check when the title is on it.
- Clear rating only shows when there is a rating to clear.

## [0.210.1] - 2026-12-26

### Fixed
- The SPOOL logo on wider screens is a sensible size again (43px instead
  of 75px).

## [0.210.0] - 2026-12-26

### Added
- New notifications, each with its own switch in Settings, Notifications:
  a new season of a show you watch ("Season 3 of X starts Mar 4"), a title
  on your watchlist now on one of your streaming services ("X is now on
  Netflix", subscription services only, checked every 3 days), and titles
  someone added to a shared list you're on (grouped over 30 minutes).
  Streaming data comes from JustWatch through TMDB, credited on the title
  page and in the footer.
- Undo after removing a title from a list: the toast stays 8 seconds and
  puts the title back in its old place, with its old date and who added it.
- A short message (up to 160 characters) with a recommendation. A mystery
  recommendation keeps it hidden until it is opened.
- My schedule accepts free time past midnight, such as 22:00 to 01:00, for
  the usual window and for single days. The time belongs to the evening it
  starts on, everywhere: the week, Tonight, Tonight at home (a block after
  midnight is drawn to its real end), the finish line and Who's watching
  tonight. The same start and end time is not saved: the form keeps what
  you typed and says why next to the field.
- Exact air times for anime that only had a date, from AniList's airing
  schedule (once a night, no key, matched by MyAnimeList id only). For now
  this mostly works for first seasons: a show's stored MyAnimeList id is
  usually its first season's, and AniList keeps each later season as a
  separate entry, so later seasons keep just the date. Nothing is guessed.

### Changed
- Home, Movies/TV/Anime and title page heroes are a little taller, and the
  picture fades into the page instead of stopping at an edge.
- Badges no longer pop up for old plays brought in by an import or a sync
  (older than 48 hours); they are counted quietly.
- Home loads faster with a big history (Continue watching reads the saved
  show details in one go).

## [0.209.1] - 2026-12-26

### Changed
- Opened content warnings are tiles now, so a movie with dozens of flagged
  topics stays easy to read: your topics first with Yes, Mixed, No or Too few
  answers on each tile, then what viewers said yes to (12 at a time, 6 on a
  phone, with Show all). Group pills (Violence, Animals, ...) narrow that
  list, and Viewers disagree, Viewers said no and Too few answers are folded
  below. Find a topic searches all of them. None of this sends a request.
- The groups for the pills come from the saved topic list. When the server
  doesn't have one yet, it's fetched right after the warnings in the same
  background job (3 requests, about once a month), within the usual limits.
- Age ratings: "Most countries say" groups ratings by age (12, 12+, 12A and
  K-12 are all 12) with one bar per age, and the full country list is folded
  under "Every country". "Where you are" uses your region from Preferences
  instead of always the US, and is left out when your country has no rating.

### Fixed
- Content warnings and age ratings now have the normal gap between them.
- Restoring a backup with a broken or huge content warning topic list no
  longer slows down or stops the restore; only plain whole topic ids are kept.

## [0.209.0] - 2026-12-26

### Added
- **Content warnings (optional).** A title's Age ratings tab (called Content warnings on shows) can show viewers' answers from [DoesTheDogDie.com](https://www.doesthedogdie.com): Yes, No or Mixed for each topic, with the topics you choose first. Your topics are private to you. Nothing is fetched until someone clicks Show warnings, one shared copy per title is kept for up to 30 days, and new lookups stop at 950 requests a month.
- It needs your own free DoesTheDogDie API key, for non-commercial use, and each server needs its own. Add it in Settings, Integrations, or set `DOESTHEDOGDIE_API_KEY`. Without a key nothing changes. Removing the key deletes everything saved from them.

### Changed
- The SPOOL logo is as tall as the navigation bar on larger screens.
- Tests run much faster: in parallel in Docker, with only the related tests while working.

### Fixed
- The Sort, Show, Who, Viewing and Year menus on Lists, a list, Badges, Household, History and Stats showed a second box inside the pill. Each is one pill now, and clicking anywhere on it, also on the word Sort, opens the menu.

## [0.208.2] - 2026-12-25

### Added
- **Activity tab on every title page.** Your own history: episodes seen, hours, sittings, a chart of when you watched, and every sitting or viewing. Below it, "At home": who in the household has started it, how far they are, and a Recommend button for everyone else.
- **New dropdowns, date and time pickers and confirm dialogs** everywhere. They work by keyboard and with screen readers, open as a sheet on phones, and long lists like time zones can be searched. Delete dialogs start on Cancel and say what they will do.

### Changed
- Drop and Resume watching are on the Watched button at the top of a show.
- Seasons are a cleaner grid of posters.
- The profile pop-up shows level, pinned badges, what someone is watching now and where their time goes.
- The time zone menu is grouped by region and lists cities.
- Discover filters, Stats and Compare are laid out in tiles.
- Episode counts come from TMDB, never from the episodes Spool happens to have stored.

### Fixed
- Long anime numbered straight through (One Piece, Naruto Shippūden) showed about twice their real episode count.
- "In cinemas" only shows while a movie is really in cinemas.
- Home: On this day sits on the left of Recently watched again.
- Discover: the Filters panel no longer opens partly off screen on phones and tablets.
- Stats: single items fill their row, and large numbers get thousands separators.
- Keys and secrets are hidden in Logs and error reports.

## [0.208.1] - 2026-12-25

### Changed
- Home: At home and On this day now sit on the right of their row.

## [0.208.0] - 2026-12-25

### Added
- **Stats: 30 days / 2026 / All time.** One switch sets the period for the whole Stats page, is kept in the address and works on other members' Stats. The streak, level, badges and household comparison stay all-time.
- **Settings:** Maintenance counts titles missing a poster, TMDB link or genres; Logs can **Run now** a missed nightly job and has **Show** and **Who** pickers; an export being built can be cancelled.
- **Settings, Integrations:** each service says **Working**, **Key not working** (with **Fix key**) or **On**, shows the redirect address to copy, and links to where its keys are made.
- **Settings, Profiles:** what each person did last ("Watched today, 07:48"), for people who share their activity.
- **Settings, My schedule:** its own Save, a "Focus on one show" card, and the week already planned.

### Changed
- **Home:** every row pairs a narrow tile with a wide one, with no gaps. Tonight shows "Free until", stills and who's watching. "Because you finished X" suggests titles like the last one you finished. Up next lists each show once. Poster rows are larger.
- **Title, movie and episode pages:** Your rating (1 to 10 in one tap) and Household in the side column; richer Details, Where to watch, Cast and crew, Media and Age ratings; collections count what you've watched; an episode shows when it's in your schedule. Rotten Tomatoes is labelled Critics, and sources without a score are left out.
- **Discover:** Add to list on the hero, posters with genre, year and your progress, an "Under two hours" row, the episode name in Airing next, and next season's anime. With no matches it names the filters that are on.
- **Search:** a show you're watching names its next episode and how far into the season you are. Adding a title that is already on the list says so.
- **Stats:** Shows completed per period, hours by type, genres split into movies and episodes, See all on the top lists, and a simpler Compare.
- **Calendar:** planned counts per day, your hours out shaded, and a clearer finish estimate.
- **Lists:** your Watchlist first, natural name order, Share, search within a list, progress and time left, and shared lists you edit offered in Add to list.
- **History, Household, Notifications, Person, Badges:** month headings, a Show filter, Mark watched and Remove on notifications, a Share button and busiest years on people, and thousands separators on XP.
- **Settings:** /settings/ opens Account and security, actions return to their own tab, avatars use softer colours (your saved colour is unchanged), and Import and backups lists the server folder first.
- **A service with no key is skipped quietly** by scheduled syncs, scores and backups instead of failing; they start working once a key is set. A key that is set but refused still reports an error.
- **Faster pages:** Home is about twice as fast for someone with many shows in progress; the Household feed and the title page load faster too.

### Fixed
- **Keys and passwords no longer appear in logs** (web, worker and scheduler, failed tasks included), error reports or saved error messages; they show as `[hidden]`. Server logs and Sentry reports written by older versions may still contain them.
- **Next episode:** seasons that haven't aired yet are no longer offered, and anime filler is skipped correctly from season 2 on. Stored next episodes correct themselves; `python manage.py fix_next_episodes` lists them and `--apply` fixes them.
- **My schedule on a rewatch:** the same block was planned again on every Home load. Fixed, and the copies this made are removed the next time the plan is rebuilt. Blocks you added by hand are never touched.
- **Badges earned through a backfill** (for example after the title-data commands) are now awarded on the nightly run, without a pop-up or feed post for plays that are long past.
- **Recommending a title someone already watched** looked sent while nothing was delivered; it now says "Seen it, not sent" when they share their activity.
- **Calendar** says "Nothing coming up" when only housemates' shared lists have releases.
- **Household's feed** goes back day by day instead of stopping at the newest 500 items.
- **History** searches as you type, and **Search** tab counts are right on every tab.
- **Home:** Mark watched on a movie in progress takes it out of Continue watching; the This month bars match their hours (also on Stats and Badges).
- **Stats** shows newly added genres, countries and cast at once.
- **Simkl** requests identify Spool the way Simkl's API now requires.
- **Sign-in and 404 pages** no longer wait for their artwork after a restart.
- **Logs on a phone** no longer squeeze the "Needs attention" notice.

No database changes in this release.

## [0.207.1] - 2026-12-24

### Fixed
- **Wrong next episode.** A show could offer an episode far ahead of where you are (watched to S4E15, but "Mark S7E1 watched"). The next episode now comes from TMDB's full season lists: the first aired episode you haven't watched after the one you watched last. An aired episode you have never watched always comes first: on a rewatch, the next rewatch episode is offered only once everything that has aired is watched. It handles a new season, specials, skipped filler, episodes marked in bulk or out of order, and shows TMDB doesn't know (those use the episodes Spool has). An episode a player is really part way through is kept. The show page, dashboard, search, schedule and Up next all give the same answer, and the dashboard never waits on TMDB for it.
  - Wrong values already stored are corrected on their own the next time the show is shown. To correct them all at once: `python manage.py fix_next_episodes` lists what it would change and why, and `python manage.py fix_next_episodes --apply` writes it. It never creates or changes a play, never touches a dropped show or an episode a player is really part way through, and running it again changes nothing.
- The header covered the top of plain pages (like History) after coming from a page with a large picture at the top. It now floats only over those pictures (including with back and forward, and when the picture loads late) and turns solid once you scroll past it.
- Menus in the big picture at the top of a page ("Add to list", "Rate", "Watched" and the others) opened behind the tabs and season posters. They now open on top, stay on screen near the edges, end above the bottom bar on phones, and work with the keyboard.
- Stats: the bar charts line up (values above, one baseline, labels below), bar heights match their values and the charts fill their tiles. Times in a chart use one format ("6h 48m"). "When you watch" has the same gap between tiles as the other sections, and the "Prime viewing window" line is gone ("Your busiest window" stays).
- The tabs on a title page no longer let the season posters show through while they stick to the top.

### Changed
- **Badges** use the new medals everywhere: on the Badges page, in a badge's details, Almost there, Stats, the profile popup, Household, comparisons, unlock messages, the level-up window, avatars and /ui-kit/. Each badge has its own picture; tiers go grey, bronze, silver, gold. A hidden badge shows a lock and its name stays secret until you earn it. Your level has its own medal (with a ribbon when large), and categories have a medal instead of a coloured dot.
- The Badges page is laid out like the design: full-width rows of equal columns (two per row on phones), Almost there across the whole width, full descriptions, progress bars in each category's colour, and "How tiers work" with each tier's XP.
- **Episode lists** on show pages look like the design: "16. Name" with the description below (hidden while "Blur unwatched episodes" is on), then date, runtime, score and who in your household watched it, in columns. The round button is green once watched, amber on your next episode and shows a clock before an episode airs. The next episode has its own lighter row. Seasons are tiles with "N of M" and the year ("Now airing" while a season is still airing), and **Mark season watched** sits at the top right, with the other season actions in its menu.
- **Continue watching** cards: on hover, keyboard focus or the first tap, the title moves up and one row shows the amber **Mark watched** button with the time left ("9 left, 24m", or "1h 14m left" for a movie). The thin progress line stays; there is no percentage, green or full-width bar any more, and **Drop** and **×** are two matching buttons.
- Rows, tiles and cards no longer have coloured left edges or gradients; only the fade over large artwork stays. Artwork placeholders are a flat colour.
- No database changes in this release.

## [0.207.0] - 2026-12-24

### Added
- A new look for the whole app: every page was redesigned, with large artwork at the top of the dashboard, Discover, title, episode and person pages.
- Quick search: press `/` anywhere (or the search icon) for results as you type, then use the arrow keys and Enter.
- Each episode now has its own page.
- Discover opens with a rotating showcase of what is trending this week.
- Title pages have an **Age ratings** tab.
- Lists can be filtered to All, Mine or Shared and sorted, and show what was added lately.
- History shows a heatmap of your year above the list of plays.
- An offline page: when you have no connection, Spool says so and offers to try again, instead of the browser's error page. It holds nothing about you, and no other page is stored.
- A banner at the top of the app when a sync keeps failing ("Trakt sync stopped", with how many runs failed and since when), linking to Connected apps. You can dismiss it in that browser.
- Settings > My schedule shows one row per weekday, each with its own free time. Turn a day off to plan nothing on it.

### Changed
- The top bar is grouped: **Discover** holds Movies, TV shows and Anime, and **Activity** holds History, Stats and Household. The household avatars are now one **Household** button.
- **Log out** is now **Sign out**, at the bottom of the account menu (and of the You sheet on phones).
- Settings has 12 sections in three groups (Personal, Data, Server):
  - Security and Danger zone are now inside **Account and security**;
  - Import and export plus Backups is now **Import and backups**;
  - Activity log and Query performance are now the **Profile changes** and **Slow queries** tabs in **Logs**;
  - in Profiles, **Add profile** is now **Create profile**.
  Old Settings links still work and lead to the new place.
- On title pages, **Cast & Crew** is now **Cast and crew**.
- Faster:
  - the dashboard loads faster for a long watch history;
  - History is faster for long binges;
  - on phones, artwork comes in sizes made for phones, Discover loads only the first showcase image, and Lists loads only the posters you can see (about 1.7 s instead of 4–6 s on a slow connection);
  - show pages no longer jump while they load.
- No database changes in this release.

## [0.206.3] - 2026-12-21

### Security
- Updated Django from 5.2.17 to 5.2.20, which fixes one critical and one high severity vulnerability along with several lesser ones, and updated the pip inside the Docker image to 26.3.1. Updating is recommended for everyone.

## [0.206.2] - 2026-12-15

### Fixed
- The `/media/` block on private folders (export files, temporary import files) could be got round with a path such as `../media/exports/...`. The path is now cleaned once and that same path is both checked and served.

## [0.206.1] - 2026-12-15

### Fixed
- Big export files (and the temporary files of file imports) can no longer be fetched through the public `/media/` address; they are only served by the download link, which checks that the file is yours.
- An export's file is now removed when its job or profile is deleted or when its build fails, and files nothing points at any more are swept after the 7 days.

## [0.206.0] - 2026-12-15

### Added
- The Letterboxd and IMDb export previews now say how many titles have no IMDb ID and offer **Fill in missing IDs**: a background job that asks TMDB for each title's IMDb ID, one request per title and only once, for the titles in your own library. It appears in Settings > Logs as Fill IMDb IDs.
- A big export (over 5,000 plays and list rows) is now built in the background: a notification and an Activity card on Import and export show what was exported and left out, with a download link that lasts 7 days and only works for your own profile. Smaller exports still download straight away. A new database table (migration 0101) tracks these.

### Fixed
- An odd id such as a superscript digit in a title's TMDB, Trakt or TVDB id could stop the Trakt export for the whole profile; such ids are now left out instead. The Letterboxd importer also checks the ids in a diary file strictly and keeps only one of them per row.

## [0.205.0] - 2026-12-15

### Added
- Three new exports in Settings > Import and export > **Export for another service**: a Trakt ZIP (the file names and shapes of Trakt's own export: history with rewatches, watched totals, ratings, watchlist and lists), a Letterboxd ZIP (diary and watchlist, movies only, ratings as stars) and an IMDb ZIP (ratings, watchlist and one file per list). Each opens a preview first: "X of Y kinds of data will be exported", with what goes in and its real count, what goes in only partly and why, and what the format cannot hold and why. The counts come from the same code that writes the file. The older exports are unchanged.
- Spool's Letterboxd import now also reads a `diary.csv` in Letterboxd's import layout (what the new Letterboxd export writes) and a `Title` column in the watchlist, so the file imports back. A `diary.csv` from Letterboxd's own account export is still ignored, as its films are already in `watched.csv`.
- These layouts are written from the formats as documented and from a real Trakt export; they have not been tried on the services themselves yet.

## [0.204.1] - 2026-12-15

### Fixed
- Sending lists to WeTrakr only adopts an existing list of the same name if it is private, so private titles are never added to a public list; otherwise Spool makes its own private list.
- A list id Spool kept from an earlier WeTrakr account is no longer trusted: it is only used if the connected account still has that list.
- A failed TMDB id lookup during a WeTrakr send no longer writes the request's address (which includes the TMDB key) to the log.

## [0.204.0] - 2026-12-15

### Added
- Sending to WeTrakr can now include more of your data. On the WeTrakr send preview there are six switches, all off until you turn them on and review what they would send: **Include rewatches** (each one becomes an extra play on WeTrakr), **Send whole-show watches** (sent as the show's known episodes), **Look up missing IDs** (a TMDB id is found for titles WeTrakr cannot identify, exact name, year and type only), **Send ratings**, **Send Watchlist** (as WeTrakr's planning list, never for a title you have watched) and **Send lists** (as private lists with the same names). With all of them off a send behaves exactly as before, and nothing already on WeTrakr is ever deleted or changed.
- A rewatch only counts as sent when WeTrakr says which play it made. If WeTrakr's answer cannot settle that (a timeout, a server error, an answer without the play), the rewatch is shown as "not confirmed" on the card, in Settings > Logs and on the preview. It is never retried by itself, because that could count it twice; **Retry anyway** sends it again after a warning.
- The preview page lists the titles WeTrakr cannot identify, so they can be fixed by hand, and the Connected apps card says how many there are.
- Ratings are sent per movie, per show and per season. Spool cannot tell a show's rating from an episode's (it lives on the latest rated watch), so a show gets one rating, the latest, and episodes are not rated one by one. WeTrakr replaces a rating it already has, and a Watchlist title you already track on WeTrakr moves to its planning list; both are spelled out next to the switches. A list WeTrakr's plan has no room for is skipped and not asked again, and a TMDB id another title already has is not given to a second title.
- A new database table (migration 0100) keeps track of what has been sent besides watches (ratings, Watchlist, lists), so each is sent once.

## [0.203.0] - 2026-12-15

### Added
- Wrapped has more to say about how you watch. Year in Review, All Time and the monthly and yearly pages now show the share of your time that was rewatches (and what you rewatched most), your longest streak and top genre, your biggest binge, the badges and level you earned in the period, and a Watchlist progress count. Year in Review and All Time also get a weekday-by-hour heatmap of when you watch and a watch personality (The Binger, The Completionist, Night Owl and so on, with the reason). Year in Review adds Discoveries: genres, countries and directors you watched for the first time. Monthly and yearly recaps and Year in Review compare with the month or year before; a first year, or a period that matches the last one exactly, shows no comparison. A section with nothing to show is left out.
- Seven new rows for the share image: Top genre, Longest streak, Rewatches, Biggest binge, Compared to the last period, Badges earned and Watch personality. Each has its own tickbox under "Show on the image" and in Settings > Wrapped. Top genre and Best streak were already at the foot of the card; they can now be hidden on their own.
- Spool now notes which Watchlist titles came off the list because you watched them (a new database table, migration 0099), so Wrapped can say how many you cleared. It only counts from this update on; earlier periods show only the titles you added.

### Changed
- With the new rows on, the share image tightens its spacing so everything still fits in the Portrait, Square and Story formats.

## [0.202.2] - 2026-12-06

### Changed
- Pages no longer pause while your badges are recounted. After you watch something, the recount used to run inside the next full page load; it now runs in the background worker, and the badges and level update a moment later. The Badges page itself still recounts on the spot, so it is always right.

## [0.202.1] - 2026-12-06

### Changed
- Settings > Logs loads about twice as fast: each of the (up to 1,000) log rows used to bring a copy of the whole profile record with it, and now only the name and id. The failure banners above the log get the same treatment.

## [0.202.0] - 2026-12-03

### Added
- Settings > Logs: the "Needs attention" notice can be dismissed. What it lists is hidden for you; anything that goes wrong afterwards shows again, and the runs stay marked in the log.

### Changed
- A failing sync (Nuvio, Trakt, Simkl and the rest) now notifies you once per outage, on the third failure in a row, instead of on every failed run. One-off timeouts and short outages only show in Settings > Logs. For a sync that runs once a day this means the notification arrives on the third day.
- Settings > Logs uses the full width of the screen; the other settings pages are unchanged.

### Fixed
- Nuvio sync retries brief failures (twice, after 2 and 5 seconds): when the server can't be reached at all, and when reading data times out. The sign-in refresh is not resent once it may have reached Nuvio, because Nuvio replaces the token on every use.

## [0.201.1] - 2026-11-28

### Fixed
- Anime with more than 1,000 episodes (One Piece, Detective Conan) now get filler and recap flags for all of them. Spool stopped reading Tenrai's episode list after 10 pages, so later episodes had no flags from it, in the episode list and in the filler-skipping progress.
- Working out which episode a player's "season 3" means no longer counts a movie as a season. Spool followed the first sequel MyAnimeList lists, which can be a film; it now follows the series, and passes through a movie or special without counting it. This applies to shows TMDB lists as a single season.
- Long background jobs stay under Tenrai's limit of 120 requests a minute. Only the per-second limit was enforced, which allowed 180 a minute.
- A failed request part-way through an anime's episode list no longer saves the partial list for a week; it is retried after an hour.
- The footer credits Tenrai (MyAnimeList) instead of Jikan, which Spool no longer uses.

## [0.201.0] - 2026-11-24

### Added
- Push notifications to the device you are using, through the browser's own push service: Settings > Notifications > "Notifications on this device" (Turn on, Send test, Turn off, and a list of your devices with Remove). It works in the browser and in the installed Spool app, with Spool closed. It uses the same Push tick-boxes as the Discord/Slack/Telegram services, so you choose what you hear about once, and the two ways of receiving are independent. Each profile can have up to 10 devices. On an iPhone or iPad it needs Spool added to the Home Screen first. It needs HTTPS, and nothing to set up on the server: Spool makes its own signing key the first time someone turns it on (optional `WEB_PUSH_VAPID_PRIVATE_KEY` / `WEB_PUSH_SUBJECT` in `.env` to pin it). New dependencies: pywebpush, py-vapid and http_ece (rebuild the image). Only browser vendors' own push hosts over https are accepted as a device address, redirects are never followed, and a device the push service reports as gone is removed automatically. See docs/NOTIFICATIONS.md.

### Changed
- The Apprise block in Settings > Notifications is now called "Push to Discord, Slack and more", to tell it apart from push on this device.

## [0.200.3] - 2026-11-24

### Fixed
- Accessibility, round two (from a scan of the live site and a crawl of 40 pages at desktop and phone width): poster cards no longer repeat the same DOM ids when a title appears in two rows on the Dashboard; the Continue Watching footer button's accessible name now includes the visible "19E left 59% - 10m" text; small links and buttons raised to at least 24px (section links, card titles, footer attribution, Activity "View List", list visibility and tags, Stats badge links, title country links, Refresh ratings, Wrapped back arrow); trailer and gallery thumbnails have names; the title details block is a plain grid instead of an invalid description list; the Profile settings heading order; contrast on badge progress, locked level names, past schedule days and list type counts.

## [0.200.2] - 2026-11-24

### Fixed
- Accessibility pass from an axe-core and WCAG 2.2 check: the focusable chart bars and heatmap cells on Stats (and the Compare decade columns, the genre bar, Person page credit note) now have an image role so their labels are read; the watch-activity heatmap and the weekly schedule are labelled scroll regions you can reach with the keyboard; text contrast raised on progress blocks (white instead of 85% white), the out-of-month days in the Calendar and the Settings sign-out/delete button; the 404 and 500 pages have a main landmark; the hidden duplicate poster links (poster cards, Discover tiles, the schedule) now carry the title as their name, so link checkers no longer see empty links.

## [0.200.1] - 2026-11-19

### Fixed
- History, the Prev, page number and Next buttons now scroll back to the top of the page after loading the new page, so you no longer have to scroll up from the bottom every time.

## [0.200.0] - 2026-11-19

### Changed
- Stats, Compare is now a head-to-head in the Stats page style (hairline dividers, no cards, no filled panels). A picker "you vs <profile>" lists every other profile; only the ones that share their activity can be picked, the rest are greyed out. A verdict row shows both profiles with their level medal and the genre match ring ("92% match, both love Drama"). Head to head has watch time, titles, shows finished and current and longest streak as two-sided bars that grow outward from a centre label: the higher value is bold white, the lower is dimmed, and bars are scaled to the higher of the two. Genres use the same two-sided bars on one scale. Titles by type is one stacked bar per profile in the movie, TV and anime colours. Release decades are grouped columns on one shared scale with the share above each bar, with everything before the 80s grouped as "Earlier". You are white and the other profile grey; no amber. On a phone each metric stacks its label above two bars.
- Empty states: "No one to compare with yet" with a link to Privacy settings when nobody shares their activity; only your own numbers with a short explanation when the compared profile has no history. The section is hidden when you are the only profile on the server.

## [0.199.1] - 2026-11-19

### Changed
- The hero on Discover (Movies, TV shows, Anime) now goes through the top 10 trending titles instead of the top 4.

## [0.199.0] - 2026-11-19

### Changed
- Calendar, My schedule is restyled to match the rest of the site: no cards or boxed panels (thin hairlines like Stats), neutral raised-grey selected states with a check on chips, white Public Sans figures instead of amber Bebas Neue, and amber only on Apply, toggles that are on, focus rings and the nav underline. "Moved to next slot" is grey; done stays green and waiting blue. Controls are 44px or more.
- New summary strip above the week grid: planned tonight (time, titles, free window), the finish line (date, titles, time left, released only) and this week (slots, on track, moved). The finish line is no longer in the rail; Watch sync stays as the small block at the bottom of it.
- The week grid is trimmed to the planned window (two hours before your earliest free time to midnight), with the free window as a faint band, a lighter today column with a white now line, past days dimmed, and today's date as a white circle. Slots have a 2px media-colour top line.
- Tonight (also on the Home dashboard) has a thin segmented bar of the planned slots in their media colours, hairline-separated rows and 44px check and skip buttons.

### Fixed
- The Week / 3 days / Day buttons threw a script error and never remembered your choice.

## [0.198.1] - 2026-11-17

### Fixed
- Activity: the poster and title of a "added ... to a list" entry are links to the title now, like the watched entries (and each stacked poster in a grouped add).

## [0.198.0] - 2026-11-17

### Added
- My schedule: "Focus on one show". Pick a TV show or anime (from your lists and what you're watching) in the plan settings and the schedule spreads just that show over your free windows, in episode order, for as long as your free days and times allow. Turn it off to go back to planning from your lists. It only applies to automatic plans.

## [0.197.0] - 2026-11-17

### Added
- My schedule: "Who's watching tonight?" on the Tonight card. Pick household profiles (you are selected by default) and get titles that suit everyone: nothing any of them has watched or dropped, drawn from the shared lists and each person's Watchlist. Titles on several of the picked profiles' lists come first, then the genres they all watch. Each suggestion shows its runtime against your free time that evening. The picked profiles are only used for that look; nothing is saved to anyone's schedule.
- A profile that doesn't share its activity only counts through the lists it has shared, and its private watch history neither filters the suggestions nor affects the shared-genre ranking.

## [0.196.2] - 2026-11-17

### Fixed
- Activity feed: titles an editor added to a shared list only show up while the list is still shared and its creator shares their activity (and the editor does too).

## [0.196.1] - 2026-11-17

### Fixed
- My schedule: episodes you didn't watch now shift forward in order. If Monday's E1-E4 were missed (or skipped), Tuesday shows E1-E4 and what was planned after moves on, instead of the missed episodes being added after everything already planned. Manual schedules are untouched.

## [0.196.0] - 2026-11-17

### Added
- Shared lists can have editors. On a shared list's page the creator picks household profiles under "Editors"; editors can add, remove and reorder titles. Only the creator can share or unshare the list, edit its tags, delete it or change the editors. An editor only counts while the list is shared, and the auto-managed Watchlist can't have editors.
- Items show "Added by <name>" on lists that have editors.
- The Activity feed credits the editor (not the list's creator) when an editor adds titles, and says whose list it is.
- Time to watch and progress on a list stay per viewer, as before.

## [0.195.1] - 2026-11-17

### Changed
- Stats: the daily breakdown, peak hours, release years and watch activity charts are amber again (the streak and watch-time figures stay neutral).

## [0.195.0] - 2026-11-17

### Changed
- Badge levels grow from 7 to 10: Virtuoso (1,500 XP), Master (2,200), Grandmaster (3,000) and Legend (4,000) on top of Newcomer to Expert. Levels 1-6 are unchanged, so nobody drops a level; the old Legend is now Virtuoso, and levels are recalculated from existing XP.
- Each level has its own flat medal: grey plain rings (1-3), blue with sprocket holes and film-strip wings (4-6), white with longer wings and light rays (7-9), and an amber Legend medal with a star, reel crown and ribbon. The large medal (frames show the step) is on the Badges page and the level-up popup; the small one (number with three step pips) is on the avatar in the navbar, friends list and quick profile, and in the Badges page level strip, where levels not reached yet are dimmed.
- The level progress block shows XP into the current level ("553 / 1,000 XP", "447 XP to Legend").
- The medals are on the UI kit page, and the levels are documented in docs/BADGES.md.

## [0.194.1] - 2026-11-17

### Changed
- The WeTrakr Connect button in Connected apps opens WeTrakr's approval page in a new tab, so the Spool page (and the code box shown for an out-of-band redirect) stays where it was.

## [0.194.0] - 2026-11-17

### Added
- Stats: compare two profiles side by side. A "Compare with" select (only profiles that share their activity; hidden when there are none) shows watch time, titles, shows finished, streak and top genres for both, plus genre bars and release-decade bars for both profiles on one chart each. Movie, TV and anime keep their media colours; the two profiles are white and grey. The taste compatibility score is unchanged.

### Fixed
- Badges of a profile that keeps its activity private are no longer shown to others (Badges page, badge detail, quick profile, member Stats), and a private profile's watches no longer feed other profiles' household badge counters.

## [0.193.0] - 2026-11-17

### Added
- Achievement badges: 29 badges in six categories (Movies, TV shows, Anime, Habits, Household and hidden Unique ones), five tiers each, counted from your whole watch history (Nuvio, Trakt and other imports, manual) and rebuilt after an import. Earned tiers stay even if a title is deleted.
- XP per tier (5/10/20/40/80, 1.5x for tiers held by under 25% of the household) and seven levels, Newcomer to Legend.
- New Badges page (level panel, stat tiles, filters, sorting, category sections) and a badge detail popup with the tier ladder, household progress and pin to profile.
- Level circle on the avatar in the navbar (hover card with XP), the friends list and the quick profile, which also shows pinned badges.
- Toast for each unlocked tier, a popup for each level-up, and optional activity-feed entries.
- Settings, Preferences, Badges: show my badges to the household, badge notifications, post badges to the activity feed.
- `manage.py rebuild_badges` backfills every profile silently.

### Changed
- The Stats page's Achievements section is replaced by a Badges summary; the old achievements module is removed.

## [0.192.0] - 2026-11-15

### Added
- Movies, TV shows and Anime have a Sort select (the tab's own order, Rating,
  Newest, Name) that applies with the current filters, and a grid / list
  switch. The list shows the same tiles as rows, two columns on desktop; the
  choice is remembered per browser.

### Changed
- Amber is gone from figures, bars, chips and highlights on Stats, Home,
  History and Calendar: they are white or raised grey now (the streak figure,
  peak-hour and daily bars, the heatmap, the unlocked achievement, today on the
  calendar, the current page number, the Filters dot). Charts keep the media
  colours.
- Switches are a solid amber track with a dark knob when on and grey when off;
  an unchecked box or radio has a grey border.
- The "Sorted by ..." text on Movies / TV shows / Anime is replaced by the Sort
  select.

To go back to the look before this release: `git reset --hard backup-before-amber-pass`.

## [0.191.0] - 2026-11-15

### Added
- Shared UI components (the Components 1 and 2 boards), one template tag per
  component in `templatetags/ui.py` with the markup in `templates/tracker/ui/`
  and the styling in app.css's "Spool UI kit" block: buttons (primary,
  secondary, ghost, danger, compact, disabled, icon), the three tab patterns
  (underline, segmented, single-select chips), chips (multi-select, removable,
  person), checkbox / radio / toggle / mark watched, search (with the "/"
  shortcut), text field (focus and error states), select, the Filters button
  with a count, pagination, page and section headers, the meta line, badges,
  stat tile, panel, skeleton, empty state, banner and toast.
- `/ui-kit/` shows every component, as the reference pages are checked against.
- One episode format: `tracker.formatting.episode_code` and `{% epcode %}` give
  `S1E9` in mono (ranges `S1E1–S1E5`). Every template now uses it; the
  `S1:E9`, `S1 E9` and zero-padded `S01E09` spellings are gone.

### Changed
- Movies, TV shows and Anime take their tabs, Filters button, pagination and
  tile meta line from the shared components; the layout is unchanged.
- Colour rules: a selected segment, chip or page number is raised grey
  (`#2a2d34`) with white text; the underline under an in-page tab is white;
  applied-filter chips are grey; the star in a meta line is no longer amber;
  section links hover white. Amber stays on the primary button, switches and
  checkboxes that are on, the focus ring and the top nav's current page.
- The thin (playback) progress bar is green; plain figure bars on Stats are
  white. Fields focus with a white border and an amber ring.
- Media colours are movie `#e8a935`, TV `#8c82d9`, anime `#2fb5a5`, and the
  type dot is 7px.
- "TV Shows" is "TV shows" in the top nav and the Stats genre switch.

## [0.190.3] - 2026-11-15

### Fixed
- Accessibility (WCAG 2.2 AA pass, attributes only, no visual change):
  - History and list pagination, History's clear-search link and the Calendar
    month arrows are reachable by keyboard (they had `hx-get` but no `href`).
  - Inputs and selects that had no accessible label now have one (list search,
    tags and Added filter, New list form, "Watched at" fields, import review and
    CSV mapping, History Period/Sort, Spin filters, range sliders, log filters).
  - Icon buttons named only by `title` also carry a matching `aria-label`.
  - Poster-only links in the activity feed, tonight's schedule and saved
    Wrapped reports announce the title or period.

## [0.190.2] - 2026-11-15

### Fixed
- Dashboard: the Watching row no longer runs two queries for every watched
  episode it steps over to reach the next unwatched one (Sentry N+1 on `/`), nor
  a count query for each card whose current episode is unwatched. A show's watch
  counts and local episodes are read once, only when a card has to step forward.
- Stats: Taste Compatibility reads everyone's genre counts in one grouped query
  instead of two queries per other profile (Sentry N+1 on `/stats/`).

## [0.190.1] - 2026-11-13

### Removed
- The Lists page is back to how it was: the per-card composition label, bar and
  progress block and the total time in the heading from 0.190.0 are gone. The
  stats strip, tab counts, sort, Hide watched and tile times stay inside a
  list's own page.

## [0.190.0] - 2026-11-13

### Added
- Lists now show what they are made of, how long they take to watch and how far
  through them you are. A list's page has a stats strip under the title:
  **Composition** (a bar in the movie, TV and anime colours with counts, labelled
  "Movies only" / "TV only" / "Anime only", "Mostly X" from 80% of one type, or
  "Mixed"), **Time to watch** (the total, split into watched and left, with a
  per-type breakdown; a movie counts its runtime, a show or anime its unwatched
  aired episodes at an average episode length, and unaired episodes are only
  mentioned) and **Progress** (the filled block by time, "142 of 286 titles
  watched", partly watched shows counting by episode). It covers the states
  movies only, anime only, mostly TV, finished ("All watched") and empty.
- The Lists page cards get a composition label and bar, the total time and a
  compact progress block, and the heading says how many hours the lists add up
  to.
- A list's All / Movies / TV / Anime tabs show counts, there is a Sort select in
  the toolbar (now including "Shortest to watch", shows with nothing left and
  finished titles last), a "Hide watched" switch, and tiles show a movie's
  runtime or a show's time left.

### Fixed
- Four Discover tests from 0.189.0 now ask for the lazy hero/grid parts
  (`?_part=hero|grid`) instead of the page shell. Test-only; no behaviour change.

### Changed
- The stats load right after the page behind skeletons of the same size (they
  need TMDB's episode counts for the shows, which are cached for hours; each
  show's result is cached and changes the moment you watch an episode). The
  strip refreshes when a title is added to or removed from the list. The Sort
  select moved out of the Filters drawer, which keeps "Added".

## [0.189.0] - 2026-11-13

### Changed
- Movies, TV shows and Anime now open with their heading, tabs and Filters
  straight away and load the two slow parts right after, behind placeholders
  of the same size: the full-width hero (its title and blurb already in place)
  and the poster grid with its pagination. Both come from the same page with
  your filters carried over (`?_part=hero` / `?_part=grid`); if one fails
  there is a Try again button, and a hero with nothing to show falls back to
  the plain heading. Nothing about what is listed, the Display preference or
  caching changed.
- Stats loads the Watch Activity heatmap and the Your Top Genres card after
  the rest of the page, behind skeleton charts, from their existing endpoints
  (the genre card keeps the page's By items / By watch time and type choice).
- Calendar opens with its tabs, filters and month switcher at once and fetches
  the Releases month grid and agenda behind a skeleton month with the right
  number of week rows; changing the month or a filter works as before.

## [0.188.0] - 2026-11-08

### Changed
- Moving around the main navigation (the top bar, the phone's bottom bar and
  the Movies / TV / Anime switcher) no longer reloads the whole document: the
  fonts, styles and scripts stay loaded and only the page body is swapped,
  with the address, title and back button still working. Back and forward now
  refetch the page instead of restoring a saved snapshot (htmx's snapshot
  cache is turned off: it stored household data in the browser and restored
  Alpine-driven pages badly).
- Hovering a nav link for a moment (or touching it) asks the server for that
  page once, ahead of the click, so what it needs from the server's caches -
  mostly TMDB lists - is warm when you open it. It does not hand the page to
  the click, and it is skipped on data-saver and 2g connections.

### Fixed
- Pages that had to survive a swapped body now clean up after themselves: the
  Movies / TV / Anime hero stops its rotation timer when you leave, the
  Discover grid's resize handling is removed with the grid, and the Calendar's
  month-sync listener is registered once however often the page is opened.

## [0.187.0] - 2026-11-08

### Changed
- A tracked title's page now goes out with its header, poster, synopsis and
  your own watch state straight away, and loads the slow TMDB-backed parts
  right after behind skeletons of the same size: the cast and director(s)
  (hero row, "Directed by" and the Cast & Crew tab), the trailer and media
  gallery, the collection, where to watch and similar titles. They arrive in
  one request (`/titles/<id>/extras/`, signed-in profiles only, like the page
  itself); if it fails, each placeholder says what couldn't load with a Try
  again button. Pages for titles not yet tracked (the preview page) are
  unchanged. Fan art was already filled in from a background fetch, so it
  is untouched.

### Fixed
- "Directed by" no longer shows a stray space before the comma between two
  directors.

## [0.186.0] - 2026-11-08

### Changed
- The Dashboard now shows its frame and the fast local rows (stats, Up Next,
  Continue Watching, the watchlist, Start Watching) straight away, and loads
  the slower blocks afterwards behind skeletons of the same size: the three
  Recommended rows, Recently Watched, On This Day and Social Activity. Each is
  its own small request with the same login and profile checks as the page,
  and a block that fails shows "Couldn't load ..." with a Try again button. A
  block with nothing to show disappears once it has loaded.

## [0.185.1] - 2026-11-06

### Fixed
- Server Integrations: blanking the WeTrakr Redirect URI field now clears it
  (it used to mean "leave unchanged", so it could only be removed together
  with the client ID and secret). The docs now say to add Spool's callback to
  the WeTrakr app instead of relying on its default `urn:` redirect.
- The "Code from WeTrakr" box no longer stays stuck on Connected apps: it
  disappears once the Redirect URI is cleared or changed, and it has a Cancel
  button.

## [0.185.0] - 2026-11-06

### Added
- WeTrakr can now be connected when its app is locked to a Redirect URI other
  than Spool's own callback, such as the out-of-band `urn:ietf:wg:oauth:2.0:oob`.
  Server Integrations has a new optional Redirect URI field (or set
  `WETRAKR_REDIRECT_URI`); leave it blank to keep using Spool's callback. With
  an out-of-band URI, WeTrakr shows a code after you approve, and Connected
  apps shows a "Code from WeTrakr" box to paste it into and finish connecting.
  Needs `python manage.py migrate` (one new column).

## [0.184.2] - 2026-11-05

### Fixed
- Title lookups by an external id (Nuvio/Trakt/Simkl sync, CSV import,
  scrobbling, Discover and search) now use Postgres JSON containment, which
  the existing GIN index serves. The previous per-key form could not use that
  index and scanned the whole titles table on every call, which added up to
  minutes of database time across a big sync.
- The Schedule page's "Finish line" estimate ran its own watched-episode
  query for every show and movie on your lists (Sentry flagged it as an N+1
  query on /calendar/schedule/estimate/). It now asks once for the whole list.

## [0.184.1] - 2026-11-05

### Changed
- The discover hero rotates every 6 seconds (was 8) and keeps rotating even when the system's "reduce motion"
  setting is on.

## [0.184.0] - 2026-11-05

### Changed
- The Movies, TV shows and Anime hero is now full width and much taller
  (about 70% of the window height), running edge to edge under the top bar.
  The page title and its one-line description sit in its top-left corner, and
  the synopsis gets three lines with a "Directed by" line underneath (shows
  without a credited director say "Created by" instead). Only page 1 has the
  hero; later pages keep the plain title row.
- Title pages: the main cast row now starts with the director(s), then a
  vertical divider, then the cast. Films with more than one director show all
  of them (in the row, the hero's "Directed by" fact and the Cast & Crew tab).

### Fixed
- A stale Discover test that asserted History's scroll-away markup against the
  Movies page.

## [0.183.0] - 2026-11-05

### Changed
- Movies, TV shows and Anime pages rebuilt to the new mockups: a 340px hero
  for the top trending titles (TMDB backdrop, left-to-right gradient, meta
  line, two-line synopsis, View details / Add to list / Trailer, four
  rotating progress dashes), underline tabs (Trending, Popular, Upcoming /
  Airing today / Airing now, Top rated), a "Hide watched" toggle beside the
  Filters button, an active-filter row with "Clear all" and the sort label,
  and a 7-column poster grid with 35 titles per page (5 rows).
- Tiles show the full title (wrapping to two lines) and a coloured type dot,
  type, year and rating; pagination buttons are 44px.
- "Airing today" (TV) and "Airing now" (anime, the last 7 days) are new tabs.

## [0.182.0] - 2026-11-05

### Changed
- The Filters drawer on Movies, TV shows and Anime is rebuilt: 440px wide, "Filters · N active" header, and sections for Genres, Year, Runtime, Rating, Language and availability, and Display (Genres and Year open, the rest collapsed, each showing its current value). Picked chips are raised with a check, the rating slider has white handles and a neutral fill with the range in mono, "Show N more services" is a neutral underlined link, and the Filters button shows a count instead of an amber dot. Amber is only the Apply button, which sits in a fixed footer with Clear all. The stray "Discover" and "Access" headings are gone.
- Display has a Show / Dim / Hide control with text labels for Watched and Watchlisted.
- Runtime options read "Under 90 min", "90–120 min", "120–150 min" and "Over 150 min".

### Fixed
- The Filters drawer stays attached to the Filters button when the page scrolls, and scrolling never closes it. It closes on the X, Escape, a click outside, the button again, or Apply. Scrolling inside it no longer scrolls the page behind it, and it fits the space under the button (above the tab bar on small screens).

## [0.181.3] - 2026-11-04

### Fixed
- A show with several Nuvio progress entries (one per episode, for example S1E8 and an older S1E6) no longer ends up on the oldest one. The most recently played in-progress episode wins, so the Continue Watching card, its order and the Friends "Watching" status follow what you actually played last.

## [0.181.2] - 2026-11-04

### Fixed
- "Watching" in the Friends menu and popup no longer shows for something that was played long ago. A title that first appears in progress, or a different one than last time, only counts as watching if Nuvio's own last-watched time is within the last 45 minutes; the time shown is that real play time. The status also drops after 2 hours instead of 6.

## [0.181.1] - 2026-11-04

### Fixed
- Continue Watching points an anime at its next canon episode instead of an unwatched filler or recap episode, and an anime whose canon episodes are all watched is completed and leaves the row. The same skip applies when an episode is marked watched in the app.
- Continue Watching rows that an older version stamped with a sync's time re-sort once from Nuvio's own play time on the next sync.

## [0.181.0] - 2026-11-04

### Added
- `manage.py nuvio_dump <username>` prints a few raw Nuvio progress and history items so the fields Nuvio sends can be checked. Read-only; never prints a token.
- An anime now counts as completed once every canon episode is watched; filler and recap episodes aren't needed. Checked on every watch, sync and scrobble, and when you open the anime's episode list. Only for anime with known filler data, and a dropped show stays dropped. The percentage shown is unchanged.

### Fixed
- Continue Watching is ordered by when an item was really played (Nuvio's own last-watched time on the item when it sends one) instead of when a sync noticed the change, so a movie you just watched no longer sits below older items.

## [0.180.1] - 2026-11-04

### Added
- The Friends menu (and the mobile More sheet) has a "Me" row above Friends that opens your own popup, including what you are currently watching.

### Changed
- Filters popovers (Discover, History, Logs) no longer close the moment you scroll. They stay under the Filters button on screen and close when you click the button again, click outside, press Esc, or scroll the button far enough away that only about 15% of the panel would still show.
- Settings > Profiles has an Owners and a Members section (each with a count) in one panel. Rows show just "Username <username>", the signed-in profile gets a "You" badge and no buttons, and the buttons are labelled "Make owner", "Demote to member", "Reset password" and "Delete profile". The Members section is hidden when there are none.
- Settings > Notifications indents each setting under its group heading, with a divider line before each group.

## [0.180.0] - 2026-11-03

### Added
- Friends menu shows what a friend is watching: a wider menu (full width on small screens) with the title, a dot and "Watching · Movie / TV S4 E2 / Anime S14 E13" on the right of each row. The row opens the friend popup; the title is its own link to that title's page.
- Friend popup has a "Currently watching" card (poster, title, type and episode, how long ago) that links to the title. Hidden when they aren't watching or have "Share my activity" off.
- "Watching" comes from Nuvio only. Each Nuvio sync compares the profile's latest in-progress item with the previous sync's snapshot: progress up or a different episode means watching; nothing moved, finished, marked watched or gone from continue-watching means not. A title that appears in progress shows as watching right away, and stops once a later sync sees the same percentage. Stored on the profile, never computed on page load, and dropped after six hours without a change.

### Changed
- "Full stats →" in the friend popup is light grey instead of amber.

## [0.179.3] - 2026-11-03

### Changed

- Settings > Profiles shows each profile's sign-in username next to its display name (for example "Member · Username maya.k"), so an owner can tell who signs in as whom.

## [0.179.2] - 2026-11-03

### Fixed

- A streaming service is shown once. TMDB lists each plan and storefront as its own provider, so a title's "Where to watch" could show Paramount Plus five times (Paramount Plus, Premium, Essential and its Amazon and Apple TV channels), and Settings > Preferences offered Paramount Plus Premium and Paramount Plus Essential, and Peacock Premium and Peacock Premium Plus, as separate services. They are now one entry each ("Paramount Plus", "Peacock"): in the Streaming services chips, in the Discover filter and in "Where to watch".
- Picking a service filters on all of its plans, so choosing Paramount Plus still finds titles on any Paramount Plus tier, and a service you picked before this (saved as one plan's id) shows as picked. Products that only share a name stay separate (YouTube Premium is not YouTube, Netflix Kids is not Netflix).

## [0.179.1] - 2026-11-03

### Fixed

- The date filters on Settings > Logs (`log_date_from`, `log_date_to`) were put into a script expression as typed in the address, so a crafted link could run script on an owner's Logs page. They are now only kept when they are a real date (and written back out as one), and the script expression escapes them as well.

## [0.179.0] - 2026-11-03

### Changed

- Settings is rebuilt from one set of shared pieces (documented in DESIGN.md > Settings), so every page now has the same frame, widths, rows, buttons, badges and wording.
  - **Page frame:** every page opens with a title and a one-line description (no icon tile), then its panels. Two content widths: narrow (720px) and wide (1040px, for Profile, Notifications, Connected apps, Import and export, Logs and Query performance). Logs is therefore no longer full width.
  - **Controls:** buttons, selects and fields are 44px tall (a 36px compact size exists for dense desktop tables only), and small grey text is the lighter grey. Each page has at most one amber button.
  - **Badges:** one status badge (a dot and a short word) replaces the "Connected", "Configured", "Not configured" and plain "On" variants. "Needs attention" is coral (Logs too), not amber.
  - **Saving:** toggles, selects and chips show "Saved" beside the control when they save, or say they couldn't. The Integrations form uses the unsaved-changes bar instead of an always-visible Save.
  - **Wording:** sentence case everywhere, including the sidebar (Connected apps, Import and export, API and sharing, Activity log, Danger zone), and links are underlined light grey, never amber.
- **Preferences:** sections instead of icon-tile cards, toggles instead of checkboxes, and Favorite genres and Streaming services as chips (the chosen ones are raised and checked, not amber).
- **Security:** labels above the fields, 44px show/hide buttons, a check that the new password is at least 8 characters and that the two match, "Change password" as the page's one amber button, and two-factor authentication with the standard "On" badge and a red outlined "Turn off".
- **Connected apps:** only accounts that keep syncing. A "Connected" section (each with its direction, schedule, last synced and Disconnect) and an "Available" list with a Connect button and a badge (Not connected, or Not set up when the server owner hasn't set it up). AniList and Kitsu ask for the username in the row; Nuvio opens its sign-in under the row. Sync now is the amber button only when a single account is connected.
- **Import and export:** file-based only, with a drop area, a Choose file button, the chosen file (name and size, with a remove button) and an Upload button for Trakt, Simkl, Letterboxd, IMDb, TV Time, Anime list, Spool backup and Other tracker, then Export and a link to automatic backups. The provider Connect buttons are gone from here (they live in Connected apps); Trakt, Simkl and Anime list link to "Connect an account instead". Notifications, My schedule, Wrapped, API and sharing, Backups, Danger zone, Profiles, Integrations, Maintenance, Activity log and Logs follow the same pieces.

### Fixed

- The Favorite genres chips on Preferences stayed as grey placeholders when the genre list failed to load or the section never scrolled into view. They now load as soon as the tab is shown, a failing TMDB lookup shows a message instead of an error, and there is a Try again button.
- Small buttons (Run, Test, Preview, Back up now, Send test and the like) were 24 to 32px tall; they are 44px now.

## [0.178.1] - 2026-11-02

### Fixed

- The Share my activity switch no longer says "Saved" when the save didn't happen. If your session had expired, the request was bounced to the sign-in page and followed, which looked like a success. It now counts only the endpoint's own 204 as saved, and an expired session (a redirect to sign-in, or the 403 the CSRF check gives once the session is gone) puts the switch back and says the session has ended, with a link to sign in.

## [0.178.0] - 2026-11-02

### Changed

- Settings > Account > Profile is reworked.
  - **Header:** "Member since <month year> · N apps connected · Manage apps" (the link goes to Connected Apps) replaces the Trakt/Simkl/WeTrakr "not connected" strip; only what is connected is counted.
  - **Photo:** one 96px round avatar with a camera button on it and Change photo / Remove buttons, instead of the native file input and the red trash button. Click the avatar, the camera or Change photo to choose a file, or drop one on the avatar; the new photo shows in the avatar before you save. Remove only appears when there is a photo, and is undone by Discard. The same limits apply (JPG, PNG or WebP, up to 5 MB), now also checked in the browser.
  - **Fields:** every label sits above its field. Display name is checked for uniqueness as you type (about 300 ms after you stop) and shows "Available" or why not; the server enforces it too (ignoring case; a name that is already a duplicate can stay while it is unchanged) and the 50-character limit. Bio has a live counter and is limited to 80 characters on the server too (an older, longer bio is kept until it is edited).
  - **Avatar color:** eight clearly different colours as 44px round buttons with a visible check and a name for screen readers (the other palette colours that read as duplicates are gone from the picker, but a profile that already has one keeps it). New profiles start with one of the eight.
  - **Saving:** the always-visible "Save profile" button is gone. A bar appears at the bottom of the form only when something changed ("You have unsaved changes", Discard, Save changes); saving says "Saved." and leaves the page clean, and leaving with unsaved changes asks first.
  - **Right-hand cards** (on a server with more than one profile): "How housemates see you" shows your avatar, name, bio and what you watched in the last two weeks, and updates as you type; and "Share my activity", now a switch that saves the moment you flip it and puts itself back with a message if the save fails. Two columns on wide screens, one on narrow ones.
- One avatar component (`partials/avatar.html`) is used by the Activity feed and the Settings preview: the photo, or the initial in dark ink on a light colour and white on a dark one. The Settings avatar no longer uses white on every colour.

## [0.177.2] - 2026-11-02

### Changed

- A person's page opens with a full-width header like a movie, TV or anime page's, instead of a bordered box: the portrait, name, departments, bio, actions and your stats sit on the page grid over a dimmed collage of their best-known posters, which stays to the right (behind the stats) and fades into the page at the bottom. The "Add unwatched to a list" menu is no longer at risk of being clipped by the header.

## [0.177.1] - 2026-11-02

### Fixed

- The longest streak (Stats, Dashboard) was too low for anyone who watched more than one thing on a day. The query that lists the days you watched something returned a day once per watch instead of once, so a second watch on the same day looked like a break in the streak. Each day is now counted once. It also reads far fewer rows, since it was returning one per watch (about 25,000 for a long history) instead of one per day (a thousand or so). The same default-ordering mistake made three "which of these titles has this profile watched" lookups read every watch row; they now read only the distinct ids.
- The seven tests that had been failing are fixed, none of them an app bug except the streak one above: a test that failed on the word "Filters" appearing in a script comment, four release-sync tests that depended on the machine's timezone and (with a TMDB key set) made real TMDB and TVmaze requests, a backfill test that hardcoded a date that has since passed, a stale expectation that a TV show's countries are ISO codes (they are resolved to names), and the demo-seed test, which failed through the streak bug.

## [0.177.0] - 2026-11-02

Run `python manage.py migrate` (migrations 0090 and 0091 add a profile setting, an account field and a few new choices; no data changes). This release adds one dependency, `defusedxml`, to `requirements.txt`, so rebuild the image.

### Added

- Settings > Logs is grouped into runs. Entries fold into one collapsible row per category per day under Today / Yesterday / date dividers: Nightly maintenance, Hourly jobs (MDBList refresh), account syncs (per profile and provider, with a cadence such as "every 30 min") and manual actions (single rows). Each row shows a status pill (green `6/6 ok`, amber `Warning`, red `Failed`, blue `running`), a "1 failed · 1 not run" note and a square per job. Groups with a failure, a missing job or a running entry open by default.
- Each nightly run is checked against the fixed list of six jobs (Release Sync, Release Notifications, Update Check, Watchlist Reminders, Log Retention, Reclassify Anime). A job with no log entry shows as a hatched "not run" row and counts against the total, and a night with no entries at all shows as `Failed · 0/6`. A job isn't called missed until 05:30 (an hour after the last one is due), and the check is off while a profile, action, provider or status filter is set.
- A Grouped / Flat list toggle (Flat is the old table), category chips with counts, Expand all / Collapse all, and a "Needs attention" strip with a Show problems button. The failure-streak banners, the filters and the 4-second polling while something runs are unchanged.
- Settings > Preferences > Appearance has **Blur unwatched episodes**, off by default and per profile. When it is on, the thumbnail of an episode you haven't watched yet is blurred: the next episode on the Continue Watching card, and every unwatched row in a show's episode list (a thumbnail shows itself while the pointer is on it, on devices with a mouse). Watched episodes, movies and titles with no episode still are untouched.
- AniList and Kitsu import and sync, by public username. Settings > Connected Apps (and Import & Export) has a card for each: type the username, Connect, choose what it may do, review the import, and Spool then re-reads the list on the card's schedule. No app registration or server setup is needed. The name is checked on connect (a typo or a private list says so at once); AniList lists are read in chunks of 500 and Kitsu's follows its own page links. Titles are matched by their MyAnimeList id when the service has one, otherwise by name and year. Plan to watch goes on the Watchlist. Sync logs and notifications work like the other providers'.
- Anime list file (XML) import: upload a MyAnimeList "Export my list" file (`.xml` or `.xml.gz`), or an AniList/Kitsu list converted to one, straight into Import Review. Entries with no dates are dated the day of the import. The file is parsed with `defusedxml`, so a crafted file can't expand entities or read local files.
- MyAnimeList's own sync was already there (it needs the server owner to register a MyAnimeList app); the new importers share its code, so statuses, scores, "watched N episodes" and the watchlist behave the same everywhere. `docs/IMPORTING.md` covers all three.

### Changed

- The Logs tab uses the full width of the page instead of stopping at 80rem (1585px of table at a 1920px window, up from 1040px), and the Detail column gets more room on very wide screens. The other Settings tabs keep their widths.
- The log row is its own include (`settings_logs_row.html`) and the table another (`settings_logs_entries.html`), shared by the flat view and every group. The grouped view pages by run (10 per page).

## [0.176.1] - 2026-11-01

### Changed

- The phone tab bar is back to the floating frosted-glass capsule (rounded, blurred and translucent, with a rim and soft shadow). DESIGN.md now names it as the one deliberate glass surface.

## [0.176.0] - 2026-11-01

Run `python manage.py migrate` (migration 0089 adds an index; nothing else changes in the database).

### Changed

- Faster household feeds. The Activity page and the Dashboard's Social Activity row sort every shared watch by time, and the only index started with the profile, so Postgres sorted the whole table to return a dozen rows. `WatchEvent.watched_at` now has its own index (migration 0089), which lets those queries read the newest rows and stop.
- The same feeds no longer read columns they never use: the profile's TOTP secret and backup codes, push URLs, webhook, preferences and bio, and the title's large cast, crew and gender lists. This makes each row lighter and keeps secrets out of feed queries.
- The "recently watched titles" lookup behind Recommended for you now asks the database for the newest N distinct titles (two queries) instead of loading a profile's entire watch history for that media type and stopping part-way through the loop.

## [0.175.3] - 2026-11-01

### Security

- The Wrapped year and month pickers no longer navigate to text read from the page. The options now hold plain numbers and the script builds the address from fixed text plus those numbers (anything that isn't a whole number is ignored). Fixes the remaining CodeQL "DOM text reinterpreted as HTML" alert on `wrapped-actions.js`.

## [0.175.2] - 2026-11-01

### Changed

- Dependency updates (patch and minor releases that fit the versions Celery, Kombu and Playwright require): django-ninja 1.7.3, pydantic 2.14.2 / pydantic_core 2.50.2, oauthlib 4.0.1, python-crontab 3.4.0, amqp 5.4.1, billiard 4.3.1, click-repl 0.4.1, annotated-types 0.8.0, wcwidth 0.9.4; Tailwind CSS 4.3.3 (build tools). Left alone on purpose: Django 6 (5.2 is the long-term-support line), redis 8 (Kombu needs below 6.5), Playwright (needs a matching browser reinstall), daisyUI 5.7 (a large jump that can shift component styles), and pyee (Playwright pins it).

## [0.175.1] - 2026-11-01

### Security

- Wrapped's Discord upload now posts to an address rebuilt from known-safe parts (one of Discord's own hosts from a fixed table, a numeric webhook id, a URL-safe token) instead of the typed-in text, so the server never connects to anything the user typed; a query string or extra path is dropped. Fixes the CodeQL "full server-side request forgery" alert.
- The saved-recap image view resolves the real file path and refuses anything outside the recaps folder, on top of the token check. Fixes the two CodeQL "uncontrolled data used in path expression" alerts.
- The Wrapped year and month pickers no longer use an inline `onchange="window.location = this.value"`; a small script follows the chosen address only if it is on this site. Fixes the two CodeQL "DOM text reinterpreted as HTML" alerts.

## [0.175.0] - 2026-11-01

### Changed

- The person (cast and crew) page is redone. A header with a dimmed backdrop of their best-known posters, a bigger portrait, department chips (Actor, Director, Producer...), born date, age and place, a short bio with "Read more", and a stats card: "X of Y watched" with a green progress bar, total watch time, a bar per department, and which housemates have watched how many of their titles (and how many you share).
- "Known for": six larger posters with the part they played ("as Gus Fring"), ranked by TMDB popularity and skipping talk-show, archive and one-or-two-episode guest appearances, with the usual watched, watching and rewatch badges.
- "Career by year": credits per release year as a bar chart drawn in the page, watched titles in amber and unwatched in grey.
- One Filmography replaces the separate "You've Watched", "Best Works", Acting and Directing grids, so a title appears once however many departments it is under. Tabs for All, Acting, Directing, Producing (and Writing when they have it) with counts; Watched/Unwatched and Movies/TV filters; sort by newest, highest rated or most popular; a grid/list switch that is remembered per browser. The grid groups credits by decade (8 across; 3 on phones) with the watched, watching and x2 badges; the list is a table with year, poster, title, role, type, rating, your status (with the episode while you are watching) and an add-to-list button, stacking into rows on phones. "Show all N credits" replaces the faded loading row.
- Poster tiles use w342 with a 1x/2x `srcset` and the list rows w185; the first row is high priority.
- Producing credits are now included (TMDB's Production department), each credit carries its role (character or job), and the per-department cap is 60 credits instead of 40.

### Added

- "Pick something unwatched" (a random released credit you haven't watched, taken to the title's page or its TMDB preview) and "Add unwatched to a list" (puts their released, unwatched credits on a list you choose, looking up at most 20 new titles per click and saying when to run it again).

### Fixed

- The person page's stats did one query per watched title and per housemate; they are now a fixed number of queries however many credits there are (covered by a query-count test).

## [0.174.0] - 2026-11-01

### Changed

- Faster pages, fewer bytes. Poster tiles in grids and rows now offer the browser two sizes (`srcset`: w185 for normal screens, w342 for 2x and up) instead of always sending w342, so a 1x screen downloads roughly half the image data on Home and Browse; the big poster on a title page stays w500. Posters are still stored at w500 and resized at render time, so existing titles pick this up with no migration or re-sync.
- The streaming-provider logos in the Browse filter panel and in Settings > Preferences (about 150 of them, shown at 18-20px, loaded eagerly even while hidden) are now `w45`, lazy, and have a width and height. Movies/TV/Anime pages no longer start about 150 extra requests.
- The UI fonts (Bebas Neue, Public Sans, JetBrains Mono) are bundled with the app (`static/fonts`, woff2, served with a long-lived immutable cache) instead of loading from Google Fonts: no third-party request or render-blocking stylesheet, and the app works offline. Public Sans and JetBrains Mono are variable files, so every weight in use comes from one file each. Latin-extended files (Slovenian, Polish, Czech... letters) are declared by unicode-range and only download when a page shows such a letter. The body face and the wordmark are preloaded. The Wrapped PNG renderer embeds the same files, so recaps render without network access.
- The first row of posters on Home (Continue Watching, Recently Watched), the first row of Movies/TV/Anime, and the title page's poster and backdrop load with `fetchpriority="high"` and are never lazy; everything below the fold stays lazy.
- Late-loading blocks show a skeleton in the shape of the real content instead of a "Loading..." line: the Dashboard's My Schedule card, Calendar > My schedule, the schedule's Finish line card, the title page's Household panel, Settings > Preferences (favorite genres) and Settings > Query performance. One shared `.skel` style, built from surface tokens; the faint sweep stops under `prefers-reduced-motion`.
- The household avatar on a title page now picks dark or white initials from the avatar colour, like the other avatars.

### Added

- `tmdb_size` and `poster_srcset` template filters.

## [0.173.0] - 2026-11-01

### Changed

- UI/UX audit pass (see `UI_UX_AUDIT.md`). The palette is a touch darker (page `#0b0d11`, surfaces and hairlines stepped to match) with the amber unchanged, and the faint text colour is lifted to `#8a8fa0` so captions, placeholders and empty states meet WCAG AA contrast.
- The phone tab bar is now a solid bar docked to the bottom edge instead of a floating frosted-glass capsule, so it no longer covers the last row of content or breaks the no-glassmorphism rule.
- The title page's main action ("Watching") is now the amber primary instead of cyan, its labels are sentence case, and the hero status chip ("Ended", "Returning") is neutral instead of amber. Labels across the app (title facts, schedule, Wrapped, Year in Review, Settings tables) are sentence case without letter-spacing, as `DESIGN.md` already required.
- Profile avatar initials pick dark or white ink from the avatar colour, so the letter stays readable on light colours (it was white on gold, 1.8:1).
- Settings → Connected Apps: "Connect" buttons are the quiet style rather than amber, so the list no longer implies an order. "Not available yet - ask" copy fixed; the empty watchlist line is plain; a falling daily average or month-over-month figure is no longer shown in error red.
- The page's right edge no longer shifts 15px between long and short pages (the scrollbar lane is always reserved).
- Small controls (calendar month arrows, History remove buttons, small buttons and segmented controls on touch screens) get a 44px hit area without changing how they look.
- Headings balance their line breaks; schedule day numbers use tabular figures; one `transition-all` removed.

### Added

- A "Skip to content" link as the first tab stop, and a default meta description.
- Colour literals in `app.css` (scrims, shadows, white-on-artwork, the soft button fill) now go through tokens.

## [0.172.2] - 2026-11-01

### Changed

- It's now clear how a recap gets saved: making the image (the first Download PNG or Copy image click for a period) saves it under **Saved recaps**. The buttons say "Saved ✓" / "Copied and saved ✓", the page updates in place (no reload) so the new recap appears there, and the hint under the preview says so. Monthly recaps are kept for a year, yearly ones for good; making another image for the same period replaces the saved one.

## [0.172.1] - 2026-11-01

### Added

- **Copy image** next to **Download PNG** on every Wrapped recap (Year, Month and Year in Review): one click copies the picture so it can be pasted straight into a chat or a post. Both buttons make the image first if it doesn't exist yet, so it's a single click either way, without leaving the page. Saved recaps get a copy button too. Copying needs https or localhost; elsewhere the Copy buttons hide and Download remains. Downloaded files say what they are and when they were made: `spool-wrapped-yearly-2026-20261101-1443.png`, `spool-wrapped-monthly-2026-10-...`, `spool-wrapped-year-in-review-2026-...`, `spool-wrapped-all-time-...`.
- **All Time can be downloaded and copied as an image too** (the same one-click buttons; the latest copy is kept). New migration `0088`.

### Fixed

- Big numbers on the cover and stat tiles (1,573 plays, 444d 21h watched) no longer run past the tile's border: each number sizes itself to the width of its tile, on Year in Review and All Time.

## [0.172.0] - 2026-11-01

### Changed

- **Wrapped has its own page.** The Year, Month and Year in Review recaps now open in their own full page inside Spool - no top nav or footer, a slim bar to switch period, and one centered column - instead of sitting in the app's dashboard layout.
- **Year in Review is a page to read through**, laid out like Trakt's but in Spool's own look: a cover with your top posters, the first play of the year, then Shows and Movies each with a weekly activity chart, hours and plays per month, the most-played titles, networks/studios as bubbles, a genre bar and a world map of the countries you watched, followed by most-watched cast, directors and writers, the last play of the year and a closing "Thanks" card. Charts are drawn in the page itself, with the map data bundled in Spool, so nothing is loaded from outside.
- **Every recap can be downloaded as a PNG**, the Year in Review included (a full-height image of the page, charts and map drawn in, made the same way as the cards and saved with the others).
- **New share image** for the Year and Month recaps: a 1080-wide card with the period as a huge title, three stat pills (hours, titles and longest streak for a month; hours, plays and titles for a year), a first-play and a last-play banner over the title's backdrop, the top 3 shows and top 3 movies, and the movies/TV/anime split with the top genre. It is drawn on the server (artwork is fetched there and inlined). The Wrapped page shows it as a scaled preview with a Format choice (Portrait 4:5, Square, Story 9:16) and tick-boxes for what appears (first and last play, top 3, split, hide my name); the choice is kept in the page address and used by "Create PNG"/"Re-create". Saved recaps show a thumbnail of their image. The four old card styles are replaced by this one design, so the Card style setting is gone.
- **Year in Review additions:** most-watched cast is split into Actors and Actresses (from TMDB's gender field, shown with a 2x2 grid with Directors and Writers, each with a title count), and **Show Trends / Movie Trends** show the most popular title that premiered each month of the year (TMDB, cached) with the ones you watched ticked. Run `manage.py enrich_titles_reports_metadata` once so existing titles get cast genders. New migration `0087`.
- **Year in Review and All Time are wider and more visual** (a 1240px page that stacks on narrow screens): a backdrop mosaic behind the cover with a fan of five posters and big stat tiles, first and last play banners over the title's backdrop, section headings, a weekly chart with gridlines and hour labels, the top five shows and movies as large poster cards with big rank numbers over a dimmed backdrop (places 6 to 10 as a list with bars), networks and studios as letter tiles with thick bars, 96px genre strips with percentages, a large world map with the ranked countries beside it, and people cards with a portrait for the featured person (looked up on TMDB). The same design is used for the Year in Review image export (now about 1320px wide).
- **All Time tab** next to Year, Month and Year in Review: totals since your first watch, where the time went, release-year histograms for shows and movies, top 10 shows and movies, genres, a countries map, networks and studios as bars and the four people cards.
- The compact Wrapped card's "Spool" style follows the app's current typography (Public Sans for headings and labels; Bebas only for the wordmark and big figures).

## [0.171.1] - 2026-11-01

### Fixed

- Turning on built-in Wrapped recaps no longer also turned on sharing your watch history with an external app through the Reports API. They are now two separate settings: recaps use their own switch (off by default, migration `0086`), and the old "share with an external Wrapped app" setting stays as it was. A small "External Wrapped app" card appears under API & Sharing only while a profile is still sharing, so it can be turned off.
- A failed Discord delivery no longer logs or stores the webhook address (its token is a secret); only the HTTP status or error type is kept.

## [0.171.0] - 2026-11-01

### Added

- **Wrapped is built in.** The monthly and yearly recap cards and the long Year in Review that used to need the separate spool-wrapped app now live in Spool, read straight from your watch history. A new **Wrapped** page (Stats -> Wrapped, or `/wrapped/`) shows any year or month in the app's own look, with a **Year in Review** tab, and **Create image** makes a PNG you can download or share. Four card styles (Spool, Classic, Minimal, Vibrant).
- **Settings -> Personal -> Wrapped** replaces the old card under API & Sharing: turn scheduled recaps on, pick monthly / yearly / Year in Review, the card style, which stats appear, and an optional Discord webhook the finished image is posted to.
- A daily job makes the month and year that just ended for everyone who has Wrapped on (once each, and it catches up after downtime) and sends a "Wrapped ready" notification (bell and push, configurable under Notifications).
- Recaps are saved: yearly recaps and Year in Review are kept for good, monthly recaps for a year after they were made (a daily job removes expired ones and their image files). A "Saved recaps" list on the Wrapped page opens or downloads any of them; re-creating a period's image replaces the old copy.
- PNG rendering uses headless Chromium (Playwright), now installed in the Docker image, so the image is larger. New migration `0085`.

### Changed

- The old "Share watch history with spool-wrapped" switch is now the master switch for the built-in Wrapped; the external Reports API is unchanged for anyone still using it.

## [0.170.1] - 2026-11-01

### Fixed

- Continue Watching now shows real progress for a movie that has no stored runtime: the percent and time left use the length Nuvio reports (stored as `duration_seconds`), then the stored runtime, then TMDB's runtime (the one the title page shows). Spool only stored a runtime once something was watched, so an in-progress movie sat at 0%. A movie that Nuvio showed as 30 minutes left no longer sits at "In progress, 0%".
- Continue Watching is ordered by when you last watched or moved each title, not by when the last sync touched it. Every sync used to re-save every row, which shuffled the whole row; now only a changed position, episode or status counts. Existing rows are ordered by their latest watch (migration `0084`).

## [0.170.0] - 2026-10-31

### Changed

- Settings panels share one pattern: a single panel with a header, then rows with the label and help text on the left and a dark dropdown/input tile on the right, dividers between, amber primary actions, neutral tiles for secondary ones and red text-only Disconnect/Clear. Built on shared `settings_card` / `settings_row` template tags and `.s-*` styles.
- Converted: Connected Apps (Nuvio, Trakt, Simkl, WeTrakr, TMDB, MyAnimeList) with a last-synced strip (amber when overdue) and Review full import / Sync now; Preferences; Notifications and Push Notifications; and the Server Integrations credential cards.
- The sync schedule is now one dropdown that saves automatically on change (with an inline "Saved"), replacing the "Sync every N day(s) at" inputs and Save button. Trakt's "import my lists" option is a row in the same form.

## [0.169.2] - 2026-10-31

### Fixed

- Anime that a player numbers differently from TMDB's own seasons now land on the right season when TMDB lists several: Bleach's Thousand-Year Blood War (Nuvio "S17", TMDB season 2) was recorded as S17E48-50 in History but never marked on the title page. A season far past TMDB's last one now maps to the latest season when the episode fits. Watches already synced under the wrong season move over on the next Nuvio sync (or via `manage.py reconcile_episode_seasons --commit`).

## [0.169.1] - 2026-10-31

### Changed

- Continue Watching cards for shows and anime now show how far through the current episode you are (position over the episode's runtime) and the time left in that episode, instead of whole-show progress, which stays on the title page. Movies already worked this way.

## [0.169.0] - 2026-10-31

### Added

- Nuvio can now sync every 30 minutes or every hour (Settings -> Nuvio -> "Sync"), not just daily, so Continue Watching positions stay current. Choosing "daily or less often" keeps the existing day/time schedule.

## [0.168.0] - 2026-10-31

### Changed

- Continue Watching cards are now one rounded panel: 120px artwork with the title and episode over it, and a single full-width footer button below. The button's background is the progress bar, with the remaining episode count (or "In progress") on the left and "63% · 2d 13h 12m" on the right, on every card including 0%. The separate progress line, percentage text and standalone check button are gone; the footer still opens the same mark-watched menu, keeps the solid green state once watched, and has a hover border and a keyboard focus ring.

## [0.167.5] - 2026-10-30

### Fixed

- The "Show all N credits" button on the person page no longer shows a double-width gap around the number.

## [0.167.4] - 2026-10-30

### Fixed

- Performance (from the query performance page): opening My Schedule no longer queues up behind another request that is mid-plan (the plan row lock was seen waiting 20s+ - a request that finds it locked now just shows the current plan); a fill no longer re-checks each movie's release date once per time window (42k identical queries); the "who is watching this title" lookup behind release notifications no longer joins watch history and progress together (150-500 ms per call); the calendar's release list and the release-sync title list no longer join watch history, progress and watchlists together and de-duplicate (100+ ms each); and title lookups by TMDB id (matching a page of discover results) use one indexed "id IN (...)" instead of an OR of 100+ pairs, plus a Postgres index (migration 0082, Postgres only).

## [0.167.3] - 2026-10-30

### Fixed

- Titles you haven't watched or listed yet now show everything a tracked title does: the IMDb / Rotten Tomatoes / Metacritic / Trakt ratings (cached by TMDB id, new table, migration 0081, and they appear on their own), and for anime the MyAnimeList score, Japanese title, studio and source, MAL's trailer, and the filler/recap badges on episodes (so "canon only" now has something to skip). Nothing is created for a title until you actually track it.

## [0.167.2] - 2026-10-30

### Fixed

- The title logo and Fanart background now show for movies, shows and anime you haven't watched or added to a list yet, not only tracked ones. They are cached by TMDB id (new table, migration 0080) and appear on their own the first time, like on tracked titles.

## [0.167.1] - 2026-10-30

### Removed

- The "Add to a list" card in the side rail of an untracked title - the "Add to list" popup under the poster does the same job (and now has a "New list…" link).

## [0.167.0] - 2026-10-30

### Changed

- Season picker on TV/anime pages redesigned: bigger posters with an "S01" chip, a green check badge once a season is complete, and under each poster a progress button (fills green as you watch, solid when complete; click to mark the season watched, or unmark it when complete) plus a chevron that opens that season's own "Mark episodes" menu (mark season, canon only for anime, mark all, and a new "Reset season progress"). Under that: season name, rating and air date. Seasons TMDB has no episodes for yet show as dimmed "Announced".
- The "Mark episodes" dropdown beside "Season N Episodes" is gone; the menu lives on each season card now.

- Trailer player redesigned: a centered lightbox on desktop and a bottom sheet on phones (drag handle, swipe down to close). Header with the poster, title and an "Open on YouTube" button; a "More videos" row (TMDB's teasers, clips and featurettes) when the title has more than one video, with "Now playing" on the current one. Plays through youtube-nocookie.com, pauses when you switch or close, locks page scroll while open and returns focus to the Trailer button. TMDB gives no video durations, so the mockup's duration chips are left out.

### Fixed

- "Add to list" on a movie/show/anime you haven't tracked yet now opens the same list popup as a tracked one (picking a list tracks the title and adds it). It used to just scroll to the side rail, so on a new title nothing visible happened - especially on phones.

## [0.166.0] - 2026-10-29

### Added

- The title logo (Fanart.tv) now appears by itself the first time you open a movie, show or anime, instead of needing a page refresh - the heading polls for it like the rating pills do, and gives up after about 30 seconds.
- On desktop, a plain "Name · Movie/TV/Anime · Year" line sits under the poster, above the action tiles, and replaces the small kind/year line above the heading (phones keep that one).

### Changed

- The title logo is a little larger.

## [0.165.0] - 2026-10-29

### Changed

- **Title page: the actions moved under the poster.** A row of four equal tiles -
  watched/status, lists, rating and trailer - now sits under the poster (and under
  the poster and title on a phone, still in one row), instead of beside the title.
  The watch-progress card is under them.
  - The status tile is neutral ("Track") until you track the title, blue while you
    are partway through a show ("Watching"), and green only once you are all caught
    up or the show has finished - it always agrees with the progress card. The lists
    tile turns amber when the title is on a list; the trailer tile only appears when
    there is a trailer.
  - Progress card states: not started ("0% - Start watching"), partway (percentage
    on the left, "Left" with the time and episodes remaining on the right), caught up
    on a show that is still airing ("All caught up"), and finished on a show that has
    ended or been cancelled ("Finished", from the show's status, never a toggle).
    The card now also shows for shows you have not started.
  - The poster column is a little wider on desktop.
- **Rating moved into a popup.** The rating tile shows your score (or "Rate") and
  opens a popup under the tiles: five stars with half-star steps, a large score
  readout, a "Clear rating" row, and a "By season" list with a rating chip for each
  season. The "Your rating" card in the side rail is gone.

### Added

- **Clear rating** - removes your score from the show while keeping your watches.
- **Season ratings** - rate each season of a show separately in the popup. They are
  part of Spool's backup export and come back when you import it (a season you have
  already rated keeps your score).

## [0.164.0] - 2026-10-29

### Added

- **Send your watch history from Spool to WeTrakr.** On the WeTrakr card (and
  when connecting) you can now choose *Send from Spool* or *Both ways*. Spool
  first shows a preview - how many movies, episodes and shows it would send,
  with examples - and nothing leaves until you confirm it. After that the daily
  sync, or **Send now**, sends only what is new.
  - Safe to repeat: WeTrakr is asked not to re-count anything the account has
    already watched, and Spool records what it sent, so nothing is counted twice.
  - Watches that came from WeTrakr are never sent back to it; rewatches,
    whole-show watches and titles WeTrakr cannot identify are not sent.
  - Respects WeTrakr's limits: writes are paced, and a send that hits the daily
    request limit carries on the next day without losing its place.
  - Turning sending off clears the go-ahead, so it asks again next time.
  - Sends show up in Settings -> Logs as "Send · WeTrakr".

## [0.163.0] - 2026-10-29

### Added

- **Choose what each connected service may do.** Every connected app (Trakt,
  Simkl, WeTrakr, Nuvio, MyAnimeList, TMDB) now has a **Sync** setting on its card
  in Settings -> Connected Apps: **Import into Spool**, or **Connected, not
  syncing**. A brand new connection now asks first - nothing is read from the
  service, and nothing in your Spool history changes, until you pick (importing
  still goes through Import Review before anything is written). "Not syncing"
  keeps the account connected without a schedule, and its Sync now / Review
  full import buttons are hidden. The setting is ready for sending data from
  Spool to a service as well; those options appear per service once that
  service's push exists.

### Changed

- Connections that already existed keep importing exactly as before. Nuvio's old
  on/off flag became this setting (off stays off).
- Reconnecting a service that is set to "not syncing" no longer starts a sync.

## [0.162.1] - 2026-10-29

### Fixed

- **WeTrakr sync now matches WeTrakr's real API.** It was written without access
  to the API and could not have worked. Checked against WeTrakr's published
  reference:
  - Every request now sends the app's client ID (`wetrakr-api-key`) and
    `wetrakr-api-version`; without them WeTrakr answered 401 to everything,
    including "Test connection".
  - Watch history is now read in WeTrakr's real shape (the WeTrakr id is the
    media object's `id`, episodes carry `season_number` with their show nested
    inside). Before, every play would have been skipped as invalid.
  - Incremental sync asks for `from_date` (it sent a parameter WeTrakr does not
    know, so each daily sync re-downloaded the whole history and burned quota).
  - The token refresh sends only what WeTrakr asks for, and pages are capped at
    WeTrakr's maximum of 100.
  - The default app-wide daily request pause is now 900 (it assumed 16,000; a
    develop key is 1,000-2,000). Raise `WETRAKR_APP_QUOTA_PAUSE_AT` once you have
    a production key.
- The docs now say that your WeTrakr app needs Spool's callback URL added as a
  redirect URI (a new app only has the out-of-band one).

## [0.162.0] - 2026-10-29

### Added

- **Watch progress on the title page** for TV shows and anime. On desktop it
  sits under the poster at the poster's width (the poster is a little larger
  now); on phones it is under the action buttons. A bar fills with how much of the series you have watched:
  the percentage (e.g. 21%), the time already watched and episodes done on the
  filled side, and the time still to go and episodes left on the other
  ("LEFT 177h 28m · 368 ep"). Only released episodes count, so an episode that
  has not aired is in neither the total nor the time left. It follows your
  watch history however a watch arrives (the buttons here, Trakt, Simkl,
  Nuvio, the Scrobble API, imports), updates straight away when you mark
  episodes watched or unwatched, and turns green with "All caught up" when
  you are level with what has aired. Time watched uses each episode's own
  runtime where it is known, otherwise the show's typical episode length.

## [0.161.0] - 2026-10-28

### Added

- **My schedule can be filled by hand.** Setting it up now asks which lists to
  use and whether it should be **Automatic** (as before) or **Manual**: a manual
  schedule starts empty, and you add a title, a day and a time (and, for a show,
  how many episodes) from an "Add to schedule" card. Slots can be removed, and
  still tick themselves off from your watch history. Switch between the two in
  Plan settings.
- A small poster next to each slot in the week view.

### Changed

- Plan settings are no longer applied the moment you tick something. Change what
  you want and press **Apply** (or **Save** in Settings -> My schedule), so
  several changes go through together. "Not applied yet" shows while there are
  unsaved changes.
- While My schedule is updating, the page dims and shows "Updating your
  schedule..." and its buttons are disabled, so it is clear something is
  happening and nothing gets clicked twice.

- The week view now fills its card down to the bottom of the sidebar beside it,
  instead of ending early with empty space underneath. It shows the whole day
  from 07:00 (earlier only if something is planned earlier) and opens on your
  free time; the slots keep their size, and the other hours are a scroll away.

### Fixed

- The week view no longer shows a vertical scrollbar when everything already
  fits (the edge hour labels were overflowing it by a few pixels).
- Two requests at once (a double click, or a refresh while it is loading) can no
  longer plan the same hours twice.

## [0.160.0] - 2026-10-28

### Added

- **My schedule** - an opt-in planner for what to watch and when. Calendar
  now has a second tab, **My schedule**: pick the lists to draw from, your
  free days and times, the media (movies, TV, anime or mixed) and the
  order, and it fits movies and episodes into your free evenings using their
  runtimes (shows get consecutive episodes per slot). Off by default and per
  profile. See docs/SCHEDULE.md.
  - A week view in the style of a TV guide: one column per day, your free
    window shaded, slots placed by time. All seven days share the width, so
    there is no sideways scrollbar unless the screen is genuinely too narrow;
    **Week / 3 days / Day** and the arrows shorten and move the view (phones
    open on Day). Vertical scrolling stays for the hours.
  - A **Tonight** card on the Dashboard and in the schedule's sidebar.
  - Slots tick themselves off from your real watch history, whichever source
    reported the watch (Trakt, Simkl, Nuvio, the Scrobble API, an import or
    Spool itself), matched by title and episode using the watch time. A slot
    you did not watch moves to the next open slot, but only after your
    connected sync sources have run and found nothing. **Mark as watched**
    and **Skip** buttons remain as a fallback.
  - A **finish line**: when your current lists could be finished at your
    schedule, counting released episodes and movies only, and updating as
    you watch, add titles or change your free time.
  - The same options live in Settings -> My schedule.

## [0.159.0] - 2026-10-28

### Added

- **Digital release notifications.** A new opt-in notification tells you when
  a movie on your watchlist becomes available to buy, rent or stream at home
  (TMDB's US digital release date). It is off by default and skips movies you
  have already watched.
- **Choose where each notification goes.** Settings → Notifications is now a
  table with one row per type and two checkboxes - In app and Push - so you
  can, for example, get sync failures in both, the watchlist time capsule in
  the bell only, and digital releases as a push only. Recommendations, the
  watchlist time capsule, backup results, import results and app updates
  (server owner) can now be switched off too; before, only new episodes,
  upcoming reminders and sync failures could.
- Backup and import results can now be sent as push notifications (a manual
  backup or import finishing or failing, and the first failure of a scheduled
  backup). They stay in-app only until you tick Push for them.

### Changed

- The three old notification toggles are carried over into the new table
  automatically: anything you had turned off stays off, in the bell and in push.
- Digital release dates are stored with the release schedule but are kept off
  the calendar, the iCal feed and Up Next.

## [0.158.2] - 2026-10-28

### Security

- Updated Pillow from 12.3.0 to 13.0.0, which fixes all 41 open Dependabot
  alerts (image-decoding memory-safety bugs - heap overflows, out-of-bounds
  reads, double frees - plus several decompression-bomb and denial-of-
  service issues in the TIFF, GIF, PDF, MIC, MSP, BMP and other decoders,
  and a bundled libopenjp2 fix). Spool only uses Pillow to check that an
  uploaded profile picture is a real image.
- Search no longer uses two regular expressions (the "&" / "and" spelling
  variants) that CodeQL flagged as potentially slow on crafted input; it
  now uses plain string handling. Behaviour is unchanged.
- Updated certifi (the trusted-certificate list used for HTTPS requests)
  to 2026.10.23, which fixes a known vulnerability in the previous pin.

### Changed

- Routine dependency updates (no breaking changes expected): cryptography
  50.0.2, gunicorn 26.2.0, psycopg 3.3.6, pydantic 2.14.1, django-ninja
  1.7.1, django-silk 5.6.0, sentry-sdk 2.73.0, apprise 2.1.0, and small
  bumps to asgiref, idna, charset-normalizer, click, Pygments, tzdata,
  tzlocal, packaging, prompt_toolkit, pyspellchecker and typing-inspection.
  Major-version upgrades (Django 6, redis 8) were deliberately left out.

## [0.158.1] - 2026-10-25

### Changed

- Query performance has its own tab in Settings (Server → Query performance),
  as wide as the Logs tab, instead of a card squeezed into Maintenance.

### Fixed

- The Query performance panel printed every query's full SQL (Django
  selects every column of every joined table) in a cramped five-column
  table, which was unreadable. Each query is now a compact entry: a
  one-line summary ("SELECT ... FROM tracker_datalog INNER JOIN ..."), its
  average / calls / total / max / cache figures underneath, and "Show SQL"
  to expand the full statement over several lines. Each query has a "Copy
  SQL" button and the panel has "Copy all as text" for pasting the whole
  list somewhere.

## [0.158.0] - 2026-10-25

### Added

- Settings → Maintenance → Query performance (owner only): the slowest
  database queries by total time, average time or call count, how much of
  each came from cache, anything averaging over 100 ms flagged, plus the
  tables Postgres mostly reads start to finish instead of through an
  index (probable missing indexes), and a "Reset statistics" button. It
  reads Postgres's `pg_stat_statements`, which the compose files now
  preload and a new migration creates.

### Changed

- **Upgrade note:** the database service in all three compose files now
  starts with `shared_preload_libraries=pg_stat_statements`, so the first
  `docker compose up -d` after updating recreates the database container
  - a few seconds of downtime while Postgres restarts. Data is untouched
  (it lives in the `db_data` volume).

## [0.157.1] - 2026-10-24

### Fixed

- You were notified "<name> watched your recommendation" even when that
  housemate keeps their activity private, which told you they had
  watched something. The notification is now skipped for private
  profiles (the recommendation is still marked as watched on their side).

## [0.157.0] - 2026-10-24

### Fixed

- Search no longer cares how a title is punctuated. "spider man",
  "spider-man" and "spiderman" now find the same things, "one punch man"
  finds One-Punch Man, "fast & furious" and "fast and furious" match,
  and "pokemon" and "pokémon" are the same search. TMDB is asked for up
  to four spellings of what you typed (the typed text, a spelling
  correction if there is one, then hyphen / no-space / no-accent /
  "&" variants), still through the existing cache.
- The "In your library" half of search missed titles whose punctuation
  or accents differed from what you typed ("One-Punch Man" for "one
  punch man"). It now ignores case, accents and punctuation and needs
  every word you typed. Titles get a new stored `search_name` for this
  (a migration fills it in for existing titles).

### Changed

- Search results are ranked: an exact title match first, then titles
  that start with what you typed, then titles containing all your words
  (ignoring a leading "the"), then by TMDB popularity. Results nobody
  has voted on go to the bottom. Library matches use the same order.
- When a spelling correction produced the top result, the page says
  "Showing results for <corrected> · Search instead for <typed>" and the
  second part runs the search exactly as typed.

## [0.156.0] - 2026-10-24

### Changed

- Redesigned the household profile popup. It now opens with "You and
  <name>" (taste match, titles you've both watched, and your shared
  favourite genre - each hidden when it can't be worked out), then
  their movies, shows finished, total watch time and streak as
  separate figures. "Where their time goes" is a single split bar with
  a 30 days | All time switch and durations in days or hours, never
  "25d 8h 26m". "Recently watched" groups plays by title ("S9E1-E8 ·
  2 sittings", or "Movie · rated 9 / 10"), each row linking to the
  title. On phones the popup is a bottom sheet with a drag handle.
- Sections of the popup and the title page's Activity tab (facts,
  timeline, plays list, household rows) are now separated by hairlines.

### Fixed

- The profile popup ignored the "Share my activity" setting and showed
  anyone's stats, counts and recent watches to the whole household. A
  profile that keeps its activity private now shows only its name and
  member-since date.
- The "Full stats" pages for another profile (Stats, History and their
  charts, at `/profile/<id>/stats/` and `/profile/<id>/history/`) had
  the same gap and could be opened for a private profile by URL. They
  now return "not found" for one; you can always open your own.

## [0.155.0] - 2026-10-24

### Added

- A redesigned "Your activity" tab on every title page. Your plays are
  grouped into sittings (plays within 6 hours of each other) and drawn
  as a timeline that fits what you did: a one-night binge shows blocks
  by time of day with break labels, a longer watch shows a proportional
  axis with one circle per sitting (nearby sittings merge) and the gaps
  between them, and a movie shows each viewing as a first watch or
  rewatch with the gap between them (empty calendar years are
  collapsed). A facts row sits above it (started / finished / took /
  longest break, or viewings / first watched / latest / longest gap) and
  an "All plays" list is grouped by sitting.
- A Household view on the same tab, shown only when another profile
  shares its activity. Shows get a row per profile with status,
  progress ("E6 of 8"), how far ahead or behind you they are, last
  watched and rating, plus a timeline of everyone's sittings on one
  axis; movies get who has watched it, viewings, ratings and a
  household average. Profiles with "Share my activity" off never get a
  row, lane, count or average. It loads only when opened. The
  sub-view is reflected in the URL as `#activity-household`.
- Recommending now lives in the Household view: a housemate who hasn't
  watched it has a Recommend button on their row, and housemates who
  keep their activity private are listed under "Recommend to" (just a
  name and a send button, no watch state). "Send as mystery" and
  housemates' replies carried over.

### Changed

- The "Recommend to" card is gone from the title page's side column.
  This also stops it showing "Already watched" for housemates who keep
  their activity private.
- The Activity tab now also appears on titles you haven't tracked yet
  (it says you haven't watched it, and is where you recommend it), and
  is called "Activity" instead of "Your activity" whenever the
  household has another profile. With only one profile nothing about
  the household or recommending is shown.
- Timeline times use the profile's own timezone (the server's when
  blank), matching every other time in the app.

## [0.154.0] - 2026-10-23

### Added

- The calendar (.ics) feed is now cached per subscription URL for 15
  minutes and sends an ETag, so calendar apps polling it get a quick
  "not modified" instead of re-running the calendar query each time.
- TMDB failures are cached for 60 seconds, and concurrent requests for
  the same uncached TMDB call now wait for one fetch instead of all
  hitting TMDB at once, so an outage no longer makes every page load
  wait out the full timeout.

### Changed

- TMDB responses are cached for different lengths depending on how
  often they change: searches 15 minutes, watch providers 12 hours,
  movie details/credits/people/collections 24 hours, genres 7 days.
  TV details and seasons stay at 6 hours since airing shows change.
- Added a test that fails if a new `stats:*` cache key isn't cleared
  when watch history changes.

## [0.153.1] - 2026-10-22

### Fixed

- The Celery worker would shut down entirely (relying on Docker to
  restart it) on any brief Redis connection blip, instead of just
  reconnecting - a setting meant to stop a *web request* from hanging
  when Redis was briefly unreachable was being applied to the
  long-running worker process too.
- The nightly release sync did 2-3 database queries per episode in a
  season instead of a handful per season, flagged by Sentry as an N+1
  query on `sync_title_release`.

## [0.153.0] - 2026-10-22

### Added

- Settings → Notifications has a new "Push notifications" card: add one
  Apprise URL per line (Discord, Slack, Telegram, Pushover, Microsoft
  Teams or Webex Teams) and new releases, upcoming releases, sync
  failures, system updates and recommendation activity are mirrored out
  through it, with a "Send test" button to check it works. Deliberately
  limited to those six hosted services rather than Apprise's full
  catalog - every other scheme (`ntfy://`, `mailto://`, `matrix://`,
  generic webhooks, ...) lets the URL's own host be anything at all,
  which is a server-side request forgery risk, not a hypothetical one.

### Fixed

- The Calendar page's "Subscribe" button could render its panel
  off-screen on mobile.
- A raw `\r`/`\r\n` in a shared Title's name could terminate an
  iCalendar content line early and inject an unescaped property into
  someone else's calendar feed.
- Settings' backup-restore links pointed at a stale tab location.

## [0.152.0] - 2026-10-22

### Added

- Calendar now has a "Subscribe" button offering a personal .ics feed
  URL - add it to Google Calendar, Apple Calendar or Outlook as a
  subscription and it stays in sync with what's on your own Calendar
  page (watching + watchlists). No login needed to fetch it - the URL
  itself is the secret, same as any other calendar subscription link -
  with a regenerate option if it ever leaks. TVmaze-enriched episodes
  carry their exact airtime; everything else is a plain all-day event
  rather than a misleading midnight time.

### Changed

- Settings' sidebar is now grouped into Personal (Account, Preferences,
  Notifications), Data (Connected Apps, Import & Export, Backups, API &
  Sharing) and, for the server owner, Server (Profiles, Integrations,
  Maintenance, Activity Log, Logs) - each collapsible, expanded by
  default. Security and Danger Zone stay as their own top-level items.
  Backups is now its own tab instead of living inside Import & Export.

## [0.151.0] - 2026-10-22

### Added

- Fanart.tv artwork support: title detail pages now show a transparent
  clearlogo over the backdrop instead of plain text where Fanart has
  one, and prefer Fanart's own backdrop over TMDB's when available.
  Optional - needs a free personal API key (Server Integrations), and
  TMDB's own poster/backdrop stay the fallback everywhere Fanart has
  nothing.
- TVmaze supplements TMDB's date-only TV air dates with an exact
  airtime and timezone, so the dashboard's Up Next card and the
  Calendar's agenda sidebar can show "Today · 9:00 PM" instead of just
  a date, using each profile's own 12h/24h time preference. No API key
  needed, movies are unaffected (TVmaze has no movie data), and the
  nightly sync stays cheap via TVmaze's own bulk "updated shows"
  endpoint rather than re-checking every tracked show individually.
  TVmaze is now credited alongside TMDB/Jikan/AniFiller in the site
  footer, per its CC BY-SA license.

## [0.150.0] - 2026-10-21

### Added

- Import & Export can now bring in IMDb ratings/watchlist CSV exports and
  Letterboxd ZIP exports (watched history, ratings and watchlist), with
  no account connection or API key needed - just upload the file. IMDb
  and Letterboxd titles match existing library titles via IMDb id or
  fuzzy name+year, the same way every other import source does, so
  re-importing or importing from a second source never creates
  duplicates. IMDb ratings use the "Date Rated" as the watched date
  (IMDb's export has no separate watched date) and skip anything without
  episode-level data - individual TV episode ratings (no season/episode
  number in the export) and whole-series ratings (Spool can only store a
  rating against one specific episode) - with a clear explanation in the
  Import Review list rather than a generic error. See
  docs/IMPORTING.md for the full breakdown of what is and isn't
  importable from each source.
- TMDB can now be connected as an account, syncing favorites and
  watchlist (movies and TV) the same way Trakt/Simkl/WeTrakr sync
  history - TMDB has no watched-history data of its own, so this only
  ever adds to lists, never creates watch events.
- MyAnimeList can now be connected as an account, syncing your anime
  list (status, score and episode progress) into watch history and the
  Watchlist. MAL only reports a cumulative episodes-watched count per
  show rather than which specific episodes, so Spool fills in the
  earliest N episodes in season/episode order to match it.
- Import & Export can now bring in a TV Time Liberator CSV export
  (movies, episodes and followed shows) - TV Time itself shut down in
  2026, so this is for migrating a historical export, not a live
  connection. Shows still missing an episode are added to the
  Watchlist; everything else matches by IMDb id or fuzzy name+year like
  every other file-based import source.

### Fixed

- Settings -> Logs' "Connect" filter was missing WeTrakr, TMDB and
  MyAnimeList connect events (only Trakt/Simkl/Nuvio were ever added to
  it) - filtering logs to "Connect" now covers every provider that can
  be connected.

## [0.149.0] - 2026-10-20

### Changed

- Extended the Import & Export card redesign to the rest of Settings:
  Preferences, Notifications, Advanced, Server Integrations and
  Maintenance are now each a list of cards with an icon badge, title and
  description, instead of plain text headers. Server Integrations splits
  what used to be grouped multi-field panels (Movie & TV data; Trakt,
  Simkl & WeTrakr; Cloud backups) into one card per provider, each with
  that provider's real logo and a status chip, matching Import & Export
  and Connected Apps exactly.

### Fixed

- A vendored icon with its own internal SVG ids (Google Drive's gradient
  mark) rendered blank whenever it appeared twice on the same page at
  once - which it now legitimately does, since Server Integrations and
  Import & Export's Automatic Backups both show it and Alpine's tabs keep
  every tab's markup in the DOM, just hidden. Two elements sharing one id
  is invalid SVG; the browser resolved both copies' `url(#id)` references
  to whichever one appeared first, leaving the other's mask empty. The
  `{% icon %}` tag now suffixes any ids a vendored SVG defines with a
  counter unique to that render, so repeats of the same icon never
  collide - a no-op for the common case, since most icons define none.



### Changed

- Redesigned Settings → Import & Export: each source (Trakt, Simkl,
  WeTrakr, Nuvio, Spool's own backup format, and a generic CSV/JSON/ZIP
  catch-all) is now its own card with the provider's real logo, a status
  chip, and inline actions, instead of one bare upload box. Unconfigured
  providers say so plainly ("ask your server owner to set up X") and show
  their mark desaturated rather than just disabling a button silently.
  IMDb, TMDB, Letterboxd, MDBList, TV Time and MyAnimeList are listed as
  "Coming soon" with their real marks, laying groundwork without
  pretending they're supported yet. Automatic Backups and Export Data got
  the same card treatment, with real icons for Google Drive, Dropbox,
  WebDAV and Server folder. Connected Apps' provider rows now show the
  same real logos instead of plain letter monograms. Danger Zone's nav
  entry and its destructive buttons now read as red at a glance instead
  of blending into the rest of the sidebar/panel.

## [0.147.0] - 2026-10-20

### Added

- Optional [Sentry](https://sentry.io) integration (`SENTRY_DSN`) for
  error tracking and performance tracing in production. Off by default —
  leave `SENTRY_DSN` unset and nothing is sent anywhere. Covers gunicorn,
  the Celery worker, and Celery beat. `SENTRY_TRACES_SAMPLE_RATE` (default
  `0`) controls what fraction of requests/tasks get a full performance
  trace (view time + DB query spans) — the thing that actually shows
  what's slow, not just that something was. See `docs/CONFIGURATION.md`.

## [0.146.1] - 2026-10-17

### Fixed

- WeTrakr's self-tracked daily request quota (see 0.146.0) only ever
  recorded one request per sync run, no matter how many pages that run
  actually fetched - a routine sync or full import that spanned several
  pages was silently undercounting its real usage against the ceiling
  the whole proactive-pacing mechanism exists to respect. Every page
  fetch, and the `/plan-usage` check, now checks and records the quota
  individually, same as the Import Review scan path already did.

## [0.146.0] - 2026-10-17

### Added

- WeTrakr connect - a fourth sync provider alongside Trakt/Simkl/Nuvio,
  same OAuth2-connect-then-Import-Review flow (see
  [Importing your data](docs/IMPORTING.md#connecting-trakt--simkl--wetrakr--nuvio)).
  WeTrakr's free plan caps a connected account at 1000 API requests/day:
  Spool checks which plan an account is on before a scan starts and
  self-paces to stay under a free account's limit. If a first-time
  import is large enough to outlast one day's quota, it pauses partway
  through - Import Review shows "Paused - waiting for quota" with
  progress so far - and resumes automatically right after the quota
  resets (shortly after midnight UTC), continuing from exactly where it
  left off rather than starting over or failing. A routine daily sync
  that hits the quota mid-run simply retries the same small delta on its
  next scheduled run. New `WETRAKR_CLIENT_ID`/`WETRAKR_CLIENT_SECRET` env
  vars (also settable under Settings → Server Integrations).

## [0.145.11] - 2026-10-17

### Fixed

- iOS launch splash was missing for iPhone 17, iPhone 17 Pro, iPhone 17
  Pro Max, and iPhone Air - their exact screen-size media queries weren't
  in the apple-touch-startup-image list yet, so none of the 28 existing
  splash images could match and the home-screen launch fell back to a
  plain black screen (the dark background with no wordmark). Added the
  3 missing size classes (6 images, both orientations).

Existing home-screen installs: iOS caches the splash/icon state from
when the app was added, not live - remove and re-add Spool from the
home screen to pick this up.

## [0.145.10] - 2026-10-17

### Added

- A real launch splash screen for the iOS home-screen install, instead
  of a blank screen: the Spool wordmark on the app's own background,
  covering every current iPhone/iPad size and both orientations (28
  images total). iOS never generates one from the web manifest the way
  Android does - it has to be an exact-pixel-match image per device
  size, or nothing shows.

### Fixed

- The PWA `<head>` metadata (icons, manifest, theme-color, and now the
  splash tags) was hand-duplicated across every standalone page -
  login, the 2FA challenge, and first-run credential setup - not just
  base.html. Confirmed live as a real gap, not just untidy: the
  color-scheme/white-flash fix from the previous release only ever
  reached base.html, so a PWA launch that opened straight to the login
  screen (the single most common cold-launch case) got none of it.
  Pulled into one shared partial every one of these pages now includes,
  so this can't drift out of sync again.

Existing home-screen installs: iOS caches the splash/icon state from
when the app was added, not live - remove and re-add Spool from the
home screen to pick this up.

## [0.145.9] - 2026-10-17

### Fixed

- iOS home-screen installs could flash white between the native launch
  splash and the page's own CSS loading (app.css is render-blocking,
  behind a Google Fonts stylesheet) - the WebView's own default canvas
  is white, and there was nothing telling it otherwise for that gap.
  Added `color-scheme: dark` plus an inline background as an earlier,
  non-network fallback, and matched the web manifest's background/theme
  color to the page's own real background (`#0e1014` - it was `#14161c`,
  a different dark shade, which stood out against the real page once
  content painted). Already-installed home-screen icons were likely
  the other half of the inconsistency - iOS captures manifest colors at
  "Add to Home Screen" time, so an existing install may need to be
  removed and re-added to pick this up.

## [0.145.8] - 2026-10-16

### Fixed

- Notifications: an "Upcoming" release reminder was never converted or
  removed once its own release date passed, so it sat under "Upcoming"
  indefinitely - and being the oldest release date in the list, it
  sorted first, making the whole section look ordered backwards.
  Reminders whose release date has already passed no longer show.

## [0.145.7] - 2026-10-16

### Fixed

- Title page's season picker: the selected season's ring still wasn't
  showing after the previous fix - `ring-inset` turned out to be a
  Tailwind v3 modifier that's a no-op in this Tailwind v4, and even
  switched to the real v4 `inset-ring-*` utilities, an inset ring on
  the same box as the full-bleed poster image was getting painted over
  by the image itself. Now rendered as its own overlay div after the
  image, which actually shows.

## [0.145.6] - 2026-10-16

### Fixed

- Activity feed: a series or season finale watched on its own (not as
  part of a binge run) showed no "completed" indication at all - only
  grouped binge entries ever got that check. Singles now get it too,
  and both singles and groups now also call out finishing just a
  *season* (previously only a full series finish was shown). History's
  own group tile gained the same season-completed indicator.
- Activity feed's binge summary read "8/37 episodes" for an 8-episode
  session of a 37-episode show, which looks like cumulative progress
  ("8 of 37 watched") rather than what it actually means ("this session
  was 8 of the show's 37 total"). Reworded to "37-episode series".

### Changed

- `episode_totals_for_group` now also returns whether the group's last
  episode completed its own season, not just the whole series.

### Fixed

- Title page's season picker: the selected season's ring looked cut off
  along the bottom edge - the picker row scrolls horizontally, which
  forces the browser to clip vertical overflow too, and the ring's
  outward box-shadow bleed was getting caught in that clip. Switched to
  an inset ring, which is drawn inside the poster instead of bleeding
  past it.

## [0.145.4] - 2026-10-16

### Fixed

- History's binge-grouped tile: the per-episode "remove" dropdown could
  render clipped to the poster's edges on some browsers despite being
  fixed-positioned - now teleported out to `<body>` so no ancestor's
  `overflow: hidden` can clip it. The group tile's sync-source badge
  (N/S/T/W) was also hidden below the `sm` breakpoint while the
  single-play tile's own badge wasn't - dropped that inconsistency now
  that it's a small icon rather than a wide text chip.

## [0.145.3] - 2026-10-16

### Changed

- History's third-party sync marker (Trakt/Simkl/Nuvio/Scrobble) is back
  to a small bluish letter badge (N/S/T/W) instead of a full-width text
  chip, on both the single-play tile and the binge-grouped tile.

## [0.145.2] - 2026-10-13

### Fixed

- WebDAV backups: `check_webdav_url`'s own validation and the actual
  HTTP connection were still two separate DNS lookups moments apart -
  a CodeQL-flagged DNS-rebinding SSRF gap even after the earlier WebDAV
  SSRF hardening pass. The connection is now pinned to the exact
  address that was validated (TLS certificate verification still checks
  the real hostname, not the pinned IP - confirmed with dedicated
  tests, including one against a real local socket).

## [0.145.1] - 2026-10-13

### Fixed

- Dashboard's Continue Watching row now scrolls horizontally in one row
  on desktop instead of wrapping into several full-height rows - a
  profile with many in-progress titles no longer pushes the rest of the
  Dashboard far down the page.

## [0.145.0] - 2026-10-13

Merges the spool-tracker-experimental redesign and features. Runs three
new migrations (0059-0061), all additive - back up the database first
as usual.

### Changed

- **Redesign.** Darker, cinematic theme on a strict application grid
  with a consistent type scale (see `DESIGN.md`). A top navigation bar
  with icons replaces the sidebar, pages are wider, and phones get a
  floating frosted-glass bottom tab bar (Home, Browse, Search, Alerts,
  You) with notifications and the profile menu in it.
- **Title pages:** poster-led hero over a full-width backdrop with
  labelled facts (Directed by, Released, Runtime, Rated, ...), genre
  chips, main cast, and a tabbed panel (Episodes / Overview / Cast &
  Crew / Your activity) beside a side rail. Long seasons show a window
  of episodes instead of every row.
- **Home:** Recommended Movies / TV / Anime as three rows under the
  Watchlist queue.
- **History** is a day-grouped poster wall again (classic Trakt style),
  distinct from Activity.
- **Lists** show 16:9 poster collages.
- **Activity:** the household leaderboard and Top 5 are always shown;
  a quiet week opens on This Year.
- **Settings → Server Integrations** is grouped into sections.

### Added

- **Person pages:** a "You've Watched" row listing the titles you've
  seen with that person.
- **Every profile always has a Watchlist** - created with the profile,
  backfilled for existing ones (an existing list named "Watchlist" is
  adopted), and it can't be deleted.
- **Full backup:** Settings → Import & Export → "Export full backup
  (JSON)" with history, ratings and every list. Importing it through
  Import Review restores the lists too.
- **Automatic backups** each profile can turn on for itself: daily,
  weekly or monthly to Google Drive, Dropbox, WebDAV (NAS, Nextcloud,
  Synology, ...) or a server folder, keeping the last N. Google Drive /
  Dropbox need an OAuth app configured once in Server Integrations (or
  `GOOGLE_CLIENT_ID`/`DROPBOX_APP_KEY` env vars) - see `docs/BACKUPS.md`.
  The worker gets a `backup_data` volume at `/app/backups`.
- **Imports and backups stay visible after leaving the page:** a live
  Activity card on Import & Export, one notification per import that
  updates as it progresses (and links to its review), and running /
  awaiting-review / finished rows in the admin Logs.
- Import Review shows progress while matching titles and a "Finishing
  up" phase after commit, instead of looking stuck.
- `docker-compose.coolify.yml` and `docs/COOLIFY.md` for running under
  Coolify behind your own Nginx Proxy Manager.

### Fixed

- Anime survives export -> import: anime series and anime films come
  back as anime (CSV, Trakt JSON and full backup); a Spool CSV's anime
  films no longer fail with "TV/anime rows need a season and episode
  number".
- Trakt JSON imports keep ratings; Trakt's own Watchlist maps onto the
  profile's Watchlist.

### Security

- WebDAV backup addresses are checked before every request: loopback,
  link-local/cloud-metadata and other special addresses are refused,
  local-network addresses are allowed only for the server owner,
  redirects aren't followed, and errors don't echo the remote response
  (CodeQL "full server-side request forgery").

## [0.144.0] - 2026-10-04

### Changed

- `InstanceConfig` (the admin-configurable Trakt/Simkl/TMDB credentials
  row) is now cached instead of hitting the database on every single
  lookup - confirmed via a real query-count probe that this alone was
  40 of 131 total queries on one Dashboard request (every TMDB call
  anywhere on the page was independently re-loading the same singleton
  row). Invalidated immediately on save, so an admin's credential
  change still takes effect right away.
- Marking an episode watched no longer recomputes your entire Continue
  Watching list (every in-progress show, TMDB calls included) just to
  refresh the one Dashboard card for the show you were watching.

Measured together on one real Dashboard request: 131 → 92 queries.

## [0.143.0] - 2026-10-04

### Changed

- Search, the person detail page, and the title detail page's trailer/
  gallery section now fire their independent TMDB calls in parallel
  instead of one after another - confirmed via django-silk profiling
  that search (up to 4 sequential calls for a query with both a year
  and a spelling correction) and person detail (2 sequential calls)
  were spending most of their load time on exactly this.

## [0.142.0] - 2026-10-04

### Changed

- `/sw.js` no longer runs through Django's template engine (and the
  profile/notification/version-check DB queries that come with it) -
  confirmed via django-silk profiling it was costing ~10 queries on
  every single call, and the browser re-registers the service worker on
  every full-page load, making it the single most-hit endpoint in the
  app. It's now served straight from an in-memory cache of the file.
- Dashboard's Continue Watching now fetches every in-progress show's
  TMDB details in parallel instead of one after another - on a cold
  cache, this was a real contributor to multi-second Dashboard loads
  (confirmed live: 9.6s for one request with several in-progress shows).

## [0.141.1] - 2026-10-04

### Fixed

- Enabling `SILK_ENABLED` at runtime 500'd on `/silk/` with "Missing
  staticfiles manifest entry" — the Dockerfile's `collectstatic` step
  runs once at build time, before any runtime `.env` is read, so Silk's
  own CSS/JS/fonts never made it into the static manifest no matter what
  you set afterward. Silk's static files are now always collected at
  build time regardless of whether it's actually turned on, so toggling
  `SILK_ENABLED` at runtime works without a rebuild, as documented.

## [0.141.0] - 2026-09-29

### Added

- A nightly cleanup job now expires abandoned Import Review sessions
  (started but never reviewed/confirmed) and discards their staged data,
  so a review nobody came back to doesn't sit around indefinitely.

## [0.140.0] - 2026-09-29

### Changed

- Connecting Nuvio for the first time now goes through **Import Review**
  too - watch history is scanned and staged for review before anything's
  written. Continue-watching progress isn't reviewable yet and still
  arrives via the normal daily sync, one day after a first reviewed
  import. Reconnecting an existing profile is unchanged. Every source
  Import Review currently supports (CSV/JSON/ZIP, Trakt, Simkl, Nuvio)
  is now wired in.

### Changed

- Connecting Simkl for the first time now goes through **Import Review**
  too, same as Trakt - nothing imports until you select and confirm it.
  Reconnecting an existing account and the scheduled sync are unchanged.

## [0.138.0] - 2026-09-29

### Changed

- Connecting Trakt for the first time no longer imports your history
  automatically. It now scans your account and takes you to **Import
  Review** to select what to bring in before anything's written -
  reconnecting an already-connected account still syncs immediately, and
  a new **Review full import** button lets a connected account run
  another reviewed import on demand. Simkl/Nuvio still sync immediately
  on connect for now; they're next.

## [0.137.0] - 2026-09-29

### Changed

- Importing a CSV/JSON/ZIP file (Settings & Import) no longer writes to
  Spool as soon as you confirm the preview. It now stages an **Import
  Review** session instead: a filterable, paginated breakdown of every
  row as New/Existing/Duplicate/Error, with selection controls (by
  content type or bucket, or row by row) — nothing is imported until you
  review it and click Import. Cancelling discards the staged review data
  and imports nothing. This is the first piece of a broader
  review-before-import system landing across Trakt/Simkl/Nuvio too.

## [0.136.0] - 2026-09-29

### Changed

- Dashboard and Stats now cache their computed watch-history numbers
  (streaks, watch time, genre breakdowns, achievements, and similar) for a
  few minutes instead of recalculating them from scratch on every visit,
  and update immediately the next time you mark something watched or
  remove it from History. Measured locally: about 73% fewer database
  queries on Stats, 15% fewer on Dashboard.
- Discover's Year filter (2+ decades selected) and Discover's own page
  load now fetch from TMDB concurrently instead of one request after
  another.

## [0.135.1] - 2026-09-27

### Fixed

- Marking an episode watched from a not-yet-tracked title's preview page
  no longer errors. Its per-episode watched button could route into the
  wrong internal state, which crashed while trying to build a URL that
  only applied to titles that aren't tracked yet.

## [0.135.0] - 2026-09-27

### Changed

- The Dashboard's three "Recommended for You" rows now share one TMDB
  request pool instead of running one after another, shortening how long
  a first, uncached page load takes - most noticeable right after opening
  Spool from its home screen icon, where that time shows as a plain black
  splash screen with no feedback.

## [0.134.0] - 2026-09-27

### Added

- A thin progress bar now appears at the top of the screen the moment you
  tap a link or button, before the response arrives - on a slow connection
  there was previously no sign a tap had registered at all. Covers both
  full page navigation and background htmx actions; excludes automatic
  background polling (Settings → Logs, pending MDBList ratings).

## [0.133.1] - 2026-09-24

### Fixed

- Shows with no watch history no longer linger in Up Next and Calendar.
  A migration removes leftover Watching entries, created when an episode
  was marked and later removed from History, that have no watched episodes
  and no player progress. It runs automatically on upgrade.

## [0.133.0] - 2026-09-24

### Added

- TV and anime episode tiles now show each episode's air date, on both the
  mobile and desktop layouts. It's omitted when TMDB has no date for the
  episode.

## [0.132.2] - 2026-09-24

### Fixed

- Removing a show's only watched episode from History no longer leaves its
  upcoming episodes in Up Next and Calendar. Marking an episode watched
  adds the show to the Watching row, and that entry now goes away with the
  last watched episode. Entries with real player progress are kept.
- Episodes in the Dashboard's Recently Watched row now open the show's page
  on that episode and highlight it, like the History page does.
- Toast notifications now appear below the top navbar instead of over it,
  on both mobile and desktop.

## [0.132.1] - 2026-09-20

### Fixed

- Marking an episode watched in Spool now puts the show on the Dashboard's
  Watching row, pointing at the latest episode watched. Previously only
  shows with progress reported by a player such as Nuvio appeared there.
- Movie cards in the Watching row now use the same watched button style as
  TV and anime cards.
- The Settings → Notifications sync failure toggle is now labeled
  "Trakt/Simkl/Nuvio". Nuvio sync failures already sent a notification
  under that toggle; only the label was missing.

## [0.132.0] - 2026-09-20

### Added

- Movie Details panel now shows the US digital release date from TMDB,
  marked "(upcoming)" while it's still in the future. It's omitted when
  TMDB has no digital date yet, which is common for new releases.

## [0.131.2] - 2026-09-19

### Fixed

- The Dashboard's Watchlist Queue, "Start Watching" row, and "Surprise
  me" only draw from the real, auto-managed Watchlist now - a custom
  list (a chronological marathon order, a curated share, ...) no
  longer leaks its titles into them as if they were watchlisted.

## [0.131.1] - 2026-09-19

### Changed

- Movie cards in the Dashboard's Watching row no longer show an
  add-to-list button next to the mark-watched button, matching the
  single-button layout TV and anime cards already use.

## [0.131.0] - 2026-09-19

### Changed

- Movies in the Dashboard's Watching row now use the same landscape card
  layout as TV and anime, with backdrop artwork, progress information,
  and a mark-watched action, instead of the old portrait poster.

## [0.130.0] - 2026-09-19

### Added

- Person (actor/director) pages now show a "Best Works" row with that
  person's highest-rated credits, above the Acting/Directing/Writing
  sections.

### Fixed

- The filmography grid's clamped view now fades out at the bottom
  instead of cutting off sharply, and a "Show less" button lets you
  collapse an expanded section again.
- The "Your Top Genres" toggle on the Stats page now updates in place
  instead of reloading the page and resetting scroll position, matching
  the Household Leaderboard fix below.

## [0.129.0] - 2026-09-19

### Added

- The Dashboard's mobile header stats and Up Next row now use an edge
  fade with previous/next arrows instead of a visible scrollbar when
  scrolling horizontally.

### Fixed

- The topbar avatar's border now reflects the profile's chosen avatar
  color instead of always showing the theme's orange.
- A TV/anime title's "Watched" button now distinguishes an in-progress
  show (blue "Watching") from a fully completed one (green "Watched"),
  matching the poster card's own watched button.
- Peak Hours on the Stats page no longer shows a redundant percentage
  next to each time bucket's play count.
- The Household Leaderboard's This Week/This Year toggle now updates in
  place instead of reloading the page and resetting scroll position.
- Deleting a title's entire watch history no longer leaves it stuck
  showing as watched in Up Next and Calendar; `WatchProgress` completion
  now re-validates immediately after any History deletion.
- `<button>` and `<select>` elements now consistently show a pointer
  cursor on hover across the app.

## [0.128.0] - 2026-09-18

### Added

- The Dashboard's Watching row now shows a landscape still of the
  in-progress episode instead of the show's cover poster, with a
  "Season Finale" badge when applicable, a mark-watched button on the
  card, and a caption showing episodes and time remaining.

## [0.127.0] - 2026-09-18

### Added

- The Dashboard's "For You" and "Because you watched" rows are replaced
  by three "Recommended for You" rows (Movies, TV, Anime), each based on
  recent watch history for that type via TMDB's similar-title
  recommendations, falling back to genre/provider preferences for
  profiles with no watch history yet.

## [0.126.1] - 2026-09-17

### Fixed

- A show's completion status could stay stuck as Completed even after
  new episodes aired, since it was only re-checked on a fresh watch
  action. The nightly release sync now also re-validates completion and
  downgrades a show back to Watching if it's fallen behind.

## [0.126.0] - 2026-09-17

### Added

- The watched checkmark now distinguishes a TV/anime title that's
  watched but not finished (blue play icon) from one that's fully
  complete (green checkmark), everywhere that button appears.
- The mobile "More" sheet is reorganized, and the Friends section
  collapses into a single toggle row instead of always listing everyone.
- The active tab in the mobile bottom navbar now gets a filled pill
  around its icon and label, matching the desktop nav; the bar itself is
  slightly taller.
- The mobile Movies/TV/Anime type switcher is now centered with an icon
  per option.

### Fixed

- "Series Completed" could incorrectly show on an earlier History/
  Activity entry after a show was later finished - it's now based on
  whether that specific entry actually ended on the real series finale,
  not the show's current state.

## [0.125.0] - 2026-09-17

### Added

- The title Details panel now shows original language and country as a
  full name with a flag, each linking to Discover pre-filtered to that
  language/country; Status now reuses the same colored badge shown in
  the header.
- TV/anime status badges now all get a real color instead of some
  rendering as plain gray.
- A not-yet-tracked TV/anime title's page now offers a "+ Mark as
  Watched" button in its header, matching what movies already had.
- History's binge/catch-up group tiles now show a "Series completed"
  badge and an episode count total, matching the Activity feed.

### Fixed

- Clickable elements built without a real button or link now show a
  pointer cursor on hover.
- Marking only one season of a multi-season show watched no longer
  incorrectly shows as "Series Completed" in History/Activity.
- A not-yet-tracked TV/anime title's "Mark as Watched" popover no longer
  renders clipped on titles with a shorter hero backdrop.
- Discover's `origin_country` filter (previously hardcoded to Japan for
  Anime) is now also available on Movies/TV via a URL parameter, with a
  dismissible "Filtered to X" banner.

## [0.124.0] - 2026-09-15

### Added

- Two-factor authentication (Settings → Security): TOTP via any
  authenticator app, QR code and manual setup, one-time backup codes,
  and a login challenge for any profile with it enabled.
- Sessions now expire after a period of inactivity (`SESSION_COOKIE_AGE`,
  14 days by default) instead of staying signed in indefinitely.
- Settings is reorganized: Import and Export are merged into one tab, a
  new Security tab holds password change and 2FA, Integrations is split
  into Connected Apps and Advanced, and the Admin Server tab is folded
  into Maintenance. Mobile's settings nav is now a dropdown.
- A not-yet-tracked TV/anime title's page now offers a "+ Mark as
  Watched" button in its header, matching movies.
- History's binge/catch-up group tiles now show a "Series completed"
  badge and an episode count total.
- Activity page profile avatars are now clickable, opening the profile
  popup.
- The Dashboard's mobile "Up Next" cards and stat pills now scroll
  horizontally in a single row instead of wrapping onto multiple lines.

### Fixed

- Two CodeQL findings: an insecure temp-file helper in test fixtures,
  and unvalidated `?next=` redirect targets in notification views.
- A Discover tile's watched/list-add popovers no longer get clipped
  inside the tile's own reveal panel.
- On touch devices, tapping a Discover tile now reveals its info/actions
  on the first tap and navigates on the second, instead of always
  navigating straight through.
- The top navbar's mobile/desktop breakpoint moved from 768px to
  1280px, fixing cut-off content on several real tablet widths.
- Removed the unused AI Recommendations settings card and its Gemini
  API key field.

## [0.123.0] - 2026-09-14

### Added

- Movies & TV / Anime discover tiles are redesigned: hovering (or
  keyboard-focusing) a tile reveals title, year, genres, and the
  watched/list actions, with the poster zooming in slightly. Genre names
  are now resolved and shown. The grid is a column wider with tighter
  gaps.
- "Surprise me" jumps to a random title from your visible watchlists,
  available on the Dashboard's Watchlist Queue and the Lists page.

### Fixed

- A discover tile's hover-reveal panel could get stuck visually
  "hovered" after navigating away and back; the reveal no longer depends
  on CSS `:hover`/`:focus-within`.

## [0.122.0] - 2026-09-13

### Fixed

- Movies & TV / Anime pages (and a person's filmography grid) now check
  watched/watchlist state in two batched queries instead of up to ~2 per
  tile, cutting query count and load time substantially on large pages.
- A title's detail/preview page now runs its TMDB lookups (cast, similar
  titles, watch providers) concurrently instead of sequentially,
  reducing time spent outside the database on a cold cache.

## [0.121.0] - 2026-09-08

### Added

- TV/anime titles now get their own header "Watched" button (previously
  movie-only), showing the same rewatch count as the poster card badge,
  with a popover for whole-show and per-season actions. The episode
  browser's own watched checkmark also gained a rewatch count and an
  updated "manage plays" popover.

## [0.120.0] - 2026-09-07

### Added

- Outbound requests to Tenrai (the MyAnimeList data source) are now
  rate-limited to stay under its public-tier request cap, with an
  automatic retry on a 429 response.

## [0.119.0] - 2026-09-07

### Changed

- The MyAnimeList integration (anime filler/recap flags, MAL enrichment,
  season-reconciliation lookups) migrated from Jikan, which has shut
  down, to Tenrai, a schema-compatible successor.

### Fixed

- The season-reconciliation MAL episode-count offset added in 0.118.0
  was silently never finding a match; it's now fixed as part of the
  Tenrai migration.

## [0.118.1] - 2026-09-07

### Fixed

- A "no match" result from the MyAnimeList lookup is now cached for an
  hour, preventing repeated live requests (and hitting rate limits) when
  reconciling a title with several affected episodes.

## [0.118.0] - 2026-09-07

### Added

- `manage.py reconcile_episode_seasons` - a one-time backfill command
  (dry run by default, `--commit` to apply) that remaps episodes
  affected by the season-numbering mismatch fixed below.

### Fixed

- A player reporting its own season split that doesn't match TMDB's
  (e.g. Nuvio splitting one TMDB season into two) could create an
  orphaned episode invisible to the episode browser. Scrobbles and
  Nuvio sync now reconcile the reported season/episode against TMDB's
  real structure, using MyAnimeList's per-cour episode counts to resolve
  the correct episode.

## [0.117.0] - 2026-09-04

### Added

- Dashboard redesign: header stats are now pills, Up Next cards show a
  day pill, "Recommended by Friends" moved into the sidebar as a compact
  carousel, and On This Day/Social Activity rows show a poster
  thumbnail.
- Stats page redesign: the hero card is now four separate cards with a
  computed Completion Efficiency figure; the genre breakdown gained a
  colored legend; Achievements show real progress bars; Taste
  Compatibility is a circular percentage ring; Release Years is now a
  real decade histogram.
- Household Activity page redesign: a day-grouped timeline replaces the
  flat list, with per-member filter pills, pagination, and poster-card
  entries. Binge sessions and bulk list-adds render as their own cards
  with total runtime; a binge ending on a show's finale is called out
  as "Series Completed". Added a Household Leaderboard and a Household
  Top 5 sidebar.
- `seed_demo` now seeds additional household profiles with their own
  watch history, pending recommendations, and on-this-day history.

### Fixed

- The top navbar's center nav could overlap the logo/search and
  notification/profile icons at certain viewport widths.
- TV/Anime detail pages: the season-poster row and episode list are now
  separately labeled "Seasons" and "Episodes".

## [0.116.1] - 2026-09-01

### Fixed

- The full notifications page is now centered in the content area
  instead of sitting flush left.
- That page's "Mark all read"/"Clear all" actions moved into the page
  itself as labeled buttons.

## [0.116.0] - 2026-09-01

### Added

- The notifications panel is redesigned: rows show a poster thumbnail
  and a per-kind icon, unread rows get an accent bar and a dismiss
  button, and rows are grouped under date headers. A new "View all
  notifications" page lists everything beyond what fits in the dropdown.

### Fixed

- The test suite's cache backend switched from `LocMemCache` back to
  `DummyCache`, fixing a cross-test data leak that caused intermittent
  test failures.

## [0.115.1] - 2026-09-01

### Fixed

- A show that drops several episodes at once no longer floods the
  notification bell with one notification per episode; they're now
  collapsed into a single notification per title per day.

## [0.115.0] - 2026-08-31

### Added

- The episode browser's season selector is now a horizontal poster-card
  row (season poster, rating, progress bar) instead of a dropdown.

### Fixed

- The trailer modal's embedded YouTube player no longer fails with
  "Error 153".
- Clicking an episode from Continue Watching, History, or Social
  Activity now lands directly on that episode and briefly highlights
  it.
- Discover pages show 3 posters per row on mobile instead of 2.
- Dashboard rows (Watchlist, Start Watching, Recently Watched, Social
  Activity, On This Day) can now be scrolled horizontally on mobile.
- The episode number badge on episode cards is legible again in some
  conditions where it had blended into the background.

## [0.114.0] - 2026-08-30

### Added

- Movie/TV/Anime detail pages now offer a trailer and a media gallery,
  with a "Watch trailer" button and a "Media" section showing the
  trailer and backdrop stills; clicking a still opens a lightbox.

## [0.113.3] - 2026-08-26

### Fixed

- Dependency security updates: Django 5.2.16 → 5.2.17 and sqlparse
  0.5.5 → 0.6.0, addressing several DoS/ReDoS advisories.
- The Docker image is now a multi-stage build - Node/npm (needed only
  to compile CSS) no longer ships in the final runtime image, removing
  a large tree of outdated JS tooling and its CVEs.
- The Dockerfile now runs `apt-get upgrade` before installing packages,
  so Debian security patches land on every build.

## [0.113.2] - 2026-08-25

### Fixed

- `merge_duplicate_titles --commit` no longer crashes when two
  colliding episodes each already have their own release-schedule row.
- The Maintenance tab's merge-preview/commit toast no longer dumps one
  line per duplicate group into a fixed-width notification; long output
  is now capped with a count.

## [0.113.1] - 2026-08-25

### Fixed

- Production errors (`DEBUG=False`) are now logged to stdout, so they
  show up in `docker compose logs` instead of disappearing silently.

## [0.113.0] - 2026-08-25

### Added

- Every nightly scheduled task now shows up in Settings → Logs with
  what it actually did, not just the worker's own log.

### Fixed

- Every sync/import path could create a duplicate title for a show
  already reclassified as Anime; titles are now matched by TMDB's own
  kind instead of local media type. `merge_duplicate_titles` can clean
  up any duplicates this already created.

## [0.112.0] - 2026-08-24

### Added

- `reclassify_anime_titles` now also runs as a nightly scheduled task,
  not just as a manually-run command.

### Fixed

- The episode browser's per-episode watched button and "Mark episodes"
  popover are no longer hidden on a title's preview page - marking an
  episode watched now materializes the title on the spot.

## [0.111.0] - 2026-08-24

### Added

- Settings → Logs' "Items" column is now a collapsible list of what was
  actually imported, not just a count, covering all sync and import
  paths.

## [0.110.1] - 2026-08-24

### Changed

- The episode browser's "Mark season watched" and "Mark all watched"
  buttons are combined into one "Mark episodes" popover, with a
  "(canon only)" option for anime that skips filler/recap episodes.

## [0.110.0] - 2026-08-23

### Added

- Anime filler/recap badges now fall back to AniFiller for anything
  MyAnimeList can't answer, used strictly as a fallback and never
  overriding a MyAnimeList answer.

## [0.109.1] - 2026-08-23

### Fixed

- Anime added via Discover's Anime tab now correctly materializes as an
  anime title instead of a plain TV title. Run
  `manage.py reclassify_anime_titles` once to fix anime added before
  this fix.

## [0.109.0] - 2026-08-18

### Added

- A read-only Reports API (`/api/reports/`) for external services to
  generate reports from watch history, built for the companion app
  [spool-wrapped](https://github.com/aljaz-h/spool-wrapped). Opt-in per
  profile via Settings → Integrations → Wrapped, authorized by a new
  `ServiceAPIKey` credential type.
- `Title.country`/`studio`/`network`/`cast`/`directors`/`writers` -
  production metadata that powers the Reports API, fetched from TMDB on
  import. Run `manage.py enrich_titles_reports_metadata` once after
  upgrading to backfill it for existing titles.

## [0.108.0] - 2026-08-18

### Changed

- The streaming-service picker no longer dumps TMDB's full ~50-100 entry
  catalog on screen; it shows the 10 most popular with a "Show N more"
  toggle.

### Fixed

- Every fixed-position popover now flips to whichever side of its
  button has room, instead of clipping off-screen near the top or
  bottom edge of the viewport.

## [0.107.0] - 2026-08-18

### Changed

- Title detail's Lists section and the Dashboard's "Recommended to you"
  cards now use the same list-picker popover every poster card has,
  instead of their own simplified controls.

### Fixed

- Every fixed-position popover now closes when the page is scrolled
  instead of staying visually pinned to its original screen position.

## [0.106.0] - 2026-08-15

### Added

- Settings → Integrations' "Custom Player" card now supports up to 5
  named API tokens per profile instead of exactly one.

## [0.105.0] - 2026-08-14

### Changed

- Redesigned the recommendation reply UI: a compact reply button opens
  a small popover instead of a permanently-expanded reaction row. The
  reaction set changed to four options focused on what's actually
  useful to hear back.

## [0.104.0] - 2026-08-14

### Added

- Optional production request/SQL/Python profiling via django-silk, off
  by default (`SILK_ENABLED` in `.env`).

### Fixed

- Startup now fails fast with a clear error if `DJANGO_SECRET_KEY` is
  missing or a placeholder while `DEBUG=False`.
- A handful of accessibility gaps: unlabeled icon-only buttons, missing
  page headings, and a missing nav landmark label.

## [0.103.1] - 2026-08-14

### Fixed

- Mobile search now reliably raises the keyboard on the first tap.
- Opening and closing mobile search no longer desyncs the bottom nav's
  fixed position on scroll.
- Calendar's day grid no longer runs narrower than the page on mobile.

## [0.103.0] - 2026-08-13

### Added

- Recommendations are now a two-way exchange: a recipient can reply
  with a quick reaction chip and/or a short message from the
  Dashboard's "Recommended to you" card, and the sender gets notified.

## [0.102.1] - 2026-08-13

### Fixed

- Four mobile-viewport bugs: Settings' Danger Zone buttons no longer
  wrap mid-word, the Calendar's day-of-week header abbreviates on
  narrow screens, the bottom nav's "More" sheet no longer drags the
  page behind it, and the mobile search button now raises the keyboard
  on the first tap.

## [0.102.0] - 2026-08-13

### Added

- Design-consistency pass: a shared dismissible toast stack replaces
  several templates' own inline banners, a themed tooltip replaces
  native browser tooltips across Settings/Stats/Person/Title Detail,
  and a shared loading spinner replaces ad hoc per-element indicators.
- Interface animations: an off-by-default Settings → Appearance toggle
  enables subtle transitions on actions, popovers, and pagination,
  respecting `prefers-reduced-motion`.

### Fixed

- History's multi-select checkboxes now use the shared themed checkbox
  style.
- `change_credentials`'s success message, and every other page's
  messages, now render consistently through the shared toast.

## [0.100.0] - 2026-08-13

### Added

- Discover preferences: Settings → Preferences gains favorite genres, a
  streaming-services picker, and a region setting, which pre-fill
  Discover's filters and power a personalized "For You" row on the
  Dashboard.

## [0.99.0] - 2026-08-13

### Added

- Blind recommendations: an optional "Send as mystery" toggle hides the
  title behind a mystery card until the recipient opens it.

## [0.98.0] - 2026-08-13

### Added

- Achievements: a Stats page badge grid checked against existing watch
  history and persisted once earned.

## [0.97.0] - 2026-08-13

### Added

- Taste Compatibility: a Stats page panel showing genre overlap between
  you and each other household profile.

## [0.96.0] - 2026-08-13

### Added

- "On This Day": a Dashboard row surfacing titles you watched on
  today's date in a previous year.

## [0.95.0] - 2026-08-13

### Added

- Watchlist time capsule: a nightly job nudges you about titles that
  have sat unwatched on your Watchlist for 6+ months.

## [0.94.0] - 2026-08-13

### Added

- Watch-roulette: a "Spin" button on any list page picks a random
  title, with optional type and max-runtime filters.

## [0.93.2] - 2026-08-12

### Changed

- Mobile bottom nav: swapped Stats for Search, moved Stats into the
  More sheet, and added a Friends list to More.

### Fixed

- Calendar's upcoming-releases panel now has a proper height limit on
  mobile instead of growing the page indefinitely.

## [0.93.1] - 2026-08-12

### Fixed

- Discover pagination now merges up to 9 TMDB pages in parallel instead
  of one after another, reducing worst-case latency. TMDB requests now
  use a shared, connection-pooled session.

## [0.93.0] - 2026-08-12

### Added

- A floating mobile-only bottom navigation bar (Home, Discover,
  Calendar, Stats, More), alongside the existing sidebar/topbar on
  desktop.

## [0.92.5] - 2026-08-12

### Fixed

- List/Watchlist views are now paginated (60 items/page) instead of
  loading every item at once. Drag-reordering still works across pages.
- The nightly release-sync job now fans out per-title instead of
  looping through every title synchronously.

## [0.92.4] - 2026-08-12

### Fixed

- Docker Compose's `web` service now respects `GUNICORN_WORKERS`/
  `GUNICORN_THREADS` instead of silently overriding them with a
  hardcoded worker count.
- Added `CELERY_WORKER_CONCURRENCY` (default 4) so a slow sync task no
  longer serializes behind other queued work.

## [0.92.3] - 2026-08-12

### Fixed

- Removed `sync_all_connected_accounts`, a leftover blanket daily-sync
  task superseded by per-account scheduled tasks.

## [0.92.2] - 2026-08-12

### Fixed

- Added composite database indexes for the four highest-traffic
  profile-scoped lookups.
- Batched `continue_watching()`'s per-show episode-count lookup into a
  single query instead of one per row.

## [0.92.1] - 2026-08-12

### Fixed

- Enabled GZip compression for dynamic HTML responses, not just static
  assets.

## [0.92.0] - 2026-08-12

### Changed

- Split the combined Movies & TV page into separate Movies and TV
  pages/nav entries, each with its own categories and filters.

## [0.91.0] - 2026-08-12

### Fixed

- An accessibility pass: popovers now close on Escape and expose
  `aria-expanded`; search inputs get a visible focus ring; decorative
  icons are hidden from screen readers; several unlabeled form controls
  now have accessible names.

## [0.90.0] - 2026-08-12

### Added

- A generic Scrobble API (`POST /api/scrobble`) - any player or script
  can report watches with a per-profile bearer token.

## [0.89.0] - 2026-08-12

### Added

- Free-text tags on Lists, set at creation or edited any time, with a
  tag filter row on the Lists overview page.

## [0.88.0] - 2026-08-12

### Added

- A "Dropped" watch status - quitting a show partway through can now be
  recorded instead of only being able to delete its progress entirely.

## [0.87.0] - 2026-08-12

### Changed

- The web process now reuses Postgres connections across requests
  instead of opening a fresh one per request.
- Added a GIN index on `Title.external_ids`.
- gunicorn's worker/thread counts are now configurable via
  `GUNICORN_WORKERS`/`GUNICORN_THREADS` and now use threads.

## [0.86.0] - 2026-08-12

### Added

- PWA support - Spool can be installed to a phone's home screen and
  runs in a standalone window. A conservative service worker only ever
  caches static assets; page/API data always hits the network.

## [0.85.0] - 2026-08-12

### Fixed

- Movies & TV and Anime's "hide watched/watchlisted" Display filter no
  longer leaves near-empty pages as you paginate.

## [0.84.3] - 2026-08-12

### Changed

- The Calendar's month switcher now sits centered in the same row as
  the type filter.

## [0.84.2] - 2026-08-12

### Changed

- The Calendar's Both/Watching/Watchlist source filter is temporarily
  disabled and always shows everything.

### Fixed

- The Calendar's agenda sidebar now scrolls to today's date on load.
- Clicking a date on the Calendar grid no longer scrolls the agenda
  sidebar past the target date's entries.

## [0.84.1] - 2026-08-12

### Changed

- The Import Data file picker is now custom-styled to match the rest
  of the site.

## [0.84.0] - 2026-08-11

### Added

- A movie/TV/anime's TMDB rating now shows on its preview page too, not
  only after it's tracked.

### Changed

- Dashboard's "Up Next" card now collapses multiple episodes of the
  same show releasing on the same day into one card.
- Dashboard's "Recently Watched" cards are bigger and fall back to
  TMDB's episode name when the local one is blank.

## [0.83.2] - 2026-08-11

### Changed

- The profile photo upload's file picker is now custom-styled to match
  the rest of the site.
- A friend's profile popup now shows "Member since" next to their role.

## [0.83.1] - 2026-08-11

### Changed

- The profile dropdown's Settings and Log out entries now show an icon
  next to their label.

## [0.83.0] - 2026-08-11

### Added

- History's binge-grouped episode tiles now show a sync-source badge,
  covering Simkl and Trakt rows too, not just Nuvio.

### Changed

- Removed the redundant MOVIE/TV badge from Movies & TV/Anime's own
  grid tiles, since every tile there is already the one type the page
  picked.

### Fixed

- The streak counter no longer resets to 0 just because you haven't
  watched anything yet today.

## [0.82.3] - 2026-08-11

### Fixed

- The Movies & TV/Anime and History Filters panels now close when the
  page is scrolled instead of staying visually stuck at their original
  position.

## [0.82.2] - 2026-08-09

### Fixed

- The header bell's unread-count badge now updates immediately after
  marking a notification read or clearing them all.

## [0.82.1] - 2026-08-09

### Changed

- Runtime bucket labels shortened for clarity.
- Genres in the Filters panel no longer scroll in a boxed
  sub-container; they wrap freely.

## [0.82.0] - 2026-08-09

### Added

- Redesigned the sign-in page: a "Keep me signed in" checkbox, a
  password visibility toggle, self-service "locked out" guidance in
  place of an email reset flow, and a footer showing the instance's
  version.

## [0.81.1] - 2026-08-09

### Changed

- Genre/Year/Runtime pills in the Filters panel use a darker unselected
  background, matching the other filter controls.

## [0.81.0] - 2026-08-09

### Added

- Marking something as watched for the first time now asks when:
  "Watched now", "On release date", or "Other date".
- `tmdb.discover_by_decades()` - merges one `/discover` call per
  selected decade so picking several decades at once shows a genuine
  interleaved mix instead of one burying the other.

### Changed

- The Movies & TV/Anime Filters panel: Runtime is now toggle buttons
  instead of a slider, and Year is now a multi-select decade chip row
  instead of a slider.
- History's Filters button now opens the same dropdown popover style as
  every other page's Filters panel.

## [0.79.1] - 2026-08-09

### Changed

- The Collection row now includes the movie you're currently viewing
  alongside its siblings, instead of omitting it.

## [0.79.0] - 2026-08-09

### Added

- A "Collection" row on a movie's detail/preview page, sourced from
  TMDB, shown whenever the movie belongs to a franchise with other
  entries.

## [0.78.1] - 2026-08-07

### Changed

- Rating pills are bigger and show each service's actual logo instead
  of a plain color dot.

## [0.78.0] - 2026-08-07

### Added

- The rating row now fills itself in automatically once a title's first
  MDBList fetch completes.

### Changed

- Rating pills redesigned to match the rest of the page; each provider
  now shows on its own native scale instead of a normalized score.

## [0.77.0] - 2026-08-07

### Added

- A "Clear" link next to each configured Trakt/Simkl/TMDB/MDBList
  credential in Server Integrations, for removing a server-stored
  override.

### Changed

- A title's rating row now shows only IMDb/Rotten Tomatoes/Metacritic/
  Trakt as icons, moved above the description.

### Fixed

- Pressing Enter in a Server Integrations field no longer submits the
  wrong "Test connection" button.
- Saving or testing a credential no longer re-renders the field blank.

## [0.76.2] - 2026-08-07

### Changed

- Server Integrations' inline "Test" buttons now match their input
  field's height and use the app's regular button style.

## [0.76.1] - 2026-08-07

### Changed

- Server Integrations' "Test connection" buttons moved inline next to
  each field, and secret/API key fields gained a reveal toggle.

## [0.76.0] - 2026-08-07

### Added

- Optional supplementary ratings from MDBList (IMDb, Rotten Tomatoes,
  Metacritic, and more) alongside the TMDB rating. Configure a free
  MDBList API key in Admin Dashboard → Server Integrations to enable
  it.

## [0.75.1] - 2026-08-06

### Fixed

- A title imported before this app tracked which TMDB catalog it came
  from could permanently show as untracked on Trending/Popular/similar
  rows, even though it was correctly marked watched in History.

## [0.75.0] - 2026-08-06

### Added

- The episode browser's watched checkmark now offers a menu once an
  episode is watched (view plays, watch again, remove last/all
  watched), instead of always logging another play.
- "Mark season watched"/"Mark all watched" flip to "Unmark" once every
  episode in that scope is already watched.

## [0.74.0] - 2026-08-06

### Added

- Notifications get a "For you"/"System" toggle to separate release and
  recommendation notifications from sync-failure/update-available ones.

### Changed

- Settings → Logs now updates itself live instead of requiring a
  manual refresh.
- Marking or unmarking a watch now updates the title page's "Your
  history" card immediately.

## [0.73.0] - 2026-08-05

### Changed

- Settings' left-hand nav now has an icon next to every item.
- "Keep logs for" moved from the Logs tab header into the Maintenance
  tab.

## [0.72.0] - 2026-08-05

### Added

- Settings → Logs gets a proper filter panel: Profile / Action Type /
  Provider / Status pill filters and a date range, replacing the old
  plain dropdown pair.

## [0.71.0] - 2026-08-05

### Added

- Settings → Logs: a "Keep logs for N days" field - a nightly job
  prunes old sync/import log rows past that age.

### Changed

- Settings → Logs now paginates at 20 entries per page instead of 50.

## [0.70.0] - 2026-08-05

### Added

- Settings → Server Integrations: a "Test connection" button next to
  each credential field, reporting success/failure without saving.
- Settings → Profiles: the server owner can now reset another
  profile's password directly.
- Settings → Maintenance: one-click buttons for `merge_duplicate_titles`
  and the TMDB backfill management commands, previously reachable only
  via the command line.
- Search now has a trigram index on title name for Postgres
  deployments, speeding up substring matching on larger libraries.

### Changed

- Images across the app now render as `<img loading="lazy">` instead
  of a CSS background image, so images below the fold no longer all
  load eagerly.

### Fixed

- Saving Server Integrations credentials, or running any Maintenance
  action, no longer bounces the admin back to the Profiles tab.

## [0.68.0] - 2026-08-05

### Fixed

- History's day-grouped pagination no longer loads a profile's entire
  watch history into memory before paginating.
- TMDB runtime/episode-count lookups now go through the same cache
  every other TMDB lookup uses.
- Stats page queries for streak and watch-time breakdown are now
  batched instead of issuing one query per type.
- Poster images in grid/carousel tiles now request smaller TMDB image
  sizes, cutting page weight.

## [0.67.0] - 2026-08-05

### Changed

- Upgraded Django 5.1.15 → 5.2.16 LTS.

## [0.66.0] - 2026-08-05

### Added

- Rate limiting on login and password/credential-change endpoints.
- CSV/JSON/zip import now enforces a 50MB upload size limit.

### Changed

- Trakt/Simkl OAuth tokens and server-entered credentials are now
  encrypted at rest.
- `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_SSL_REDIRECT`,
  and HSTS are now configurable via `.env`.
- CSV export neutralizes formula-injection characters in exported
  title names; CSV/JSON/zip import validates and truncates fields
  before they reach the database.
- Bumped `cryptography` to 50.0.0.

### Security

- Full access-control/IDOR review of owner-only pages and
  profile-scoped data - no issues found.

## [0.65.3] - 2026-08-05

### Fixed

- Trakt/Simkl import now uses the TMDB id Trakt/Simkl already provide
  instead of re-deriving it with a fuzzy search, fixing titles that
  showed as unwatched on the Discover grid despite being in History.

## [0.65.2] - 2026-08-02

### Fixed

- Movies & TV / Anime's results grid no longer leaves a stray tile or
  two dangling alone on the last row.

## [0.65.1] - 2026-08-02

### Fixed

- Calendar's agenda sidebar no longer grows unbounded when it has more
  releases than the grid has room for.
- The refresh button's tooltip now makes clear the sync runs in the
  background and won't be reflected until the page is reloaded.

## [0.65.0] - 2026-08-02

### Added

- Calendar: a manual refresh button kicks off the release sync
  immediately instead of waiting for its nightly run.

### Changed

- Calendar's source filter is now a segmented tab control matching the
  rest of the app.
- The agenda sidebar now stretches to match the calendar grid's actual
  height.

## [0.64.1] - 2026-08-02

### Added

- Episode browser: an upcoming episode now shows a countdown pill
  based on its TMDB air date.

## [0.64.0] - 2026-08-02

### Changed

- Calendar's release sync now pulls a TV show's whole current season
  instead of only TMDB's single "next episode". Movie releases are now
  synced regardless of whether the date has already passed.

## [0.63.1] - 2026-08-02

### Fixed

- Nuvio sync now backfills the History "N" source marker onto rows
  logged before the marker existed.

## [0.63.0] - 2026-08-02

### Added

- History rows synced from Nuvio now carry a small "N" marker so
  they're visually distinguishable from other sources.
- Dashboard's Social Activity row: episode watches now show a
  season/episode pill on the poster.

## [0.62.3] - 2026-08-02

### Changed

- Dashboard's Watching row: the progress bar now sits above the title
  as a filled pill with its caption centered inside it.

## [0.62.2] - 2026-08-02

### Changed

- Person detail page redesign: header and personal stats now live in
  one unified card. Each filmography section shows only its first two
  rows by default, with a "Show all N credits" button to reveal the
  rest.

## [0.62.1] - 2026-08-02

### Fixed

- A movie and a TV/anime title sharing the same raw TMDB numeric id
  could get treated as the same title when matched against the local
  library; matching now also checks the stored TMDB kind (movie vs.
  TV).

## [0.62.0] - 2026-08-02

### Added

- Person detail page (`/person/<tmdb_id>/`) - click through from any
  cast or director credit to see their bio/photo alongside
  household-specific stats and a filmography grouped by
  Acting/Directing/Writing.

### Changed

- Cast/director entries on the title detail page are now links when
  TMDB has a person id for them.

## [0.61.6] - 2026-08-02

### Changed

- Removed the redundant watched checkmark on episode thumbnails in the
  episode browser.
- The "Details" panel on a show/anime's title page now sits between
  Cast and Episodes.

## [0.61.5] - 2026-08-01

### Fixed

- Horizontally-scrolling card rows now use a thin, theme-colored
  scrollbar instead of the raw OS one.

## [0.61.4] - 2026-08-01

### Removed

- The "Not in your library yet" banner on preview title pages.

## [0.61.3] - 2026-08-01

### Changed

- Title detail hero now sits flush against the navbar and no longer
  has film-strip perforation borders.
- "If you like this, check out" is now a single horizontally scrolling
  row instead of a wrapping grid.

## [0.61.2] - 2026-08-01

### Fixed

- Title detail hero's full-bleed edges left a growing gap on wide
  monitors; corrected the margin so it cancels out at every width.

## [0.61.1] - 2026-08-01

### Added

- A "Details" panel below Cast (status, original language, budget,
  revenue, production companies, country - whichever the title
  actually has).

### Changed

- Title detail page's hero backdrop is now full-bleed instead of
  sitting in a padded panel.
- "If you like this, check out" now follows the new Details panel
  immediately.
- Sidebar's "Recommend to" list now caps at 4 visible people with a
  "+N more" toggle.

## [0.61.0] - 2026-08-01

### Added

- Title detail page's synopsis now has a "Description" heading above
  it.

### Fixed

- Trakt/Simkl/Nuvio sync could each create a duplicate title for one
  already synced through a different provider; all three now check for
  an existing title matched by TMDB id first. A new
  `manage.py merge_duplicate_titles` command cleans up any duplicates
  already created.

## [0.60.5] - 2026-07-31

### Changed

- The episode browser's "Mark season watched"/"Mark all watched"
  buttons now match the season dropdown's height.
- An episode card's per-episode watched button is now a box that fills
  the available height, matching the poster grid's own watched button.

## [0.60.4] - 2026-07-31

### Added

- History tiles' delete button is now always visible instead of
  hover-only. Binge-group tiles get their own delete button, guarded
  by a confirm dialog stating the exact play count.

## [0.60.3] - 2026-07-31

### Changed

- History now paginates by calendar date (10 dates per page) instead
  of by rendered tile count.

## [0.60.2] - 2026-07-31

### Fixed

- History paginated by raw watch-event rows instead of the tiles
  actually rendered, so a heavy binge day could eat an entire page's
  budget. Pagination now operates on the grouped tiles themselves.

## [0.60.1] - 2026-07-31

### Added

- A dismiss option on Dashboard Watching tiles for entries abandoned
  partway through, which nothing can auto-detect. Removes only the
  progress row; watch history is untouched.

### Fixed

- Nuvio-synced "Watching" entries could sit stuck near-finished
  indefinitely; an item within 2 minutes of its own duration is now
  treated as finished and marked completed.

## [0.60.0] - 2026-07-31

### Added

- Nuvio Cloud integration - a third sync source alongside Trakt/Simkl,
  per-profile, pulling watch history and continue-watching progress via
  email/password login.
- New `tmdb.find_by_imdb_id` - matches a title by IMDb id directly,
  used when Nuvio hands over an IMDb id.

### Note

- Nuvio has no documented API; this integration is built from a
  third-party open-source reference implementation and is unverified
  against a live account.

## [0.59.1] - 2026-07-31

### Added

- Import Data now accepts `.json` and `.zip` files, not just `.csv`,
  including Trakt's own export zip.
- Rows sourced from Trakt-shaped JSON/zip imports now carry a Trakt id,
  so they dedupe against a title already synced via Trakt OAuth.

### Fixed

- Importing a real Trakt export zip could fail partway through and
  miss most rewatch history. Non-history JSON files in the zip are now
  skipped entirely, and imports over 500 rows now run in the background
  instead of inside the request, avoiding request timeouts.

### Note

- The exact JSON structure inside a real Trakt export zip is
  unverified against a live export; a mismatched file will show as
  parse errors in the preview step rather than importing wrong data.

## [0.58.1] - 2026-07-31

### Changed

- Settings → Logs is wider now and gained a profile filter and a
  newest/oldest sort toggle.
- The merged sync/import/export/connect feed now looks back over the
  most recent 1000 rows per table instead of 200.

## [0.58.0] - 2026-07-30

### Added

- Settings → Admin → Logs - a new tab that broadens the old Sync Log
  page into one paginated feed across every profile, covering
  Trakt/Simkl syncs and connect attempts, and CSV import/export, each
  with status and an expandable error message.
- `/settings/sync-log/` now redirects to Settings → Logs.

## [0.57.0] - 2026-07-30

### Added

- `manage.py seed_demo` - populates a disposable dev database with
  realistic demo data.
- `setup.sh`/`setup.ps1` - one-shot install scripts that write a
  working `.env` and bring the Docker Compose stack up.
- `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`.
- A GitHub Pages landing page and real screenshots.

### Changed

- `README.md` rewritten with a banner, badge row, table of contents,
  and a Screenshots section.

## [0.56.8] - 2026-07-29

### Changed

- Stats page hero card's streak/movies/shows items now spread across
  the full card width instead of clumping on the left.

## [0.56.7] - 2026-07-29

### Changed

- Movies-watched and shows-completed on the Stats page hero card are
  now two separate icon-badged items instead of one combined line.

## [0.56.6] - 2026-07-29

### Changed

- The Stats page's hero card now uses a bold typographic headline for
  the streak instead of a dial.

## [0.56.5] - 2026-07-29

### Changed

- Reworked the profile popup's streak card into a bold typographic
  headline with a "Personal best N days" line and a clean stats row
  below it.

## [0.56.4] - 2026-07-29

### Changed

- Applied the same days-first display flip to the profile popup's
  "Combined" rows as the Stats page change in the previous release.

## [0.56.3] - 2026-07-29

### Changed

- Stats page's "Combined" rows now lead with a whole rounded day count
  and show the precise hour/minute figure in parentheses.

## [0.56.2] - 2026-07-29

### Changed

- "Social Activity" cards are back to the normal vertical poster
  style, with the watcher pill overlaid on the poster's corner;
  "Recently Watched" keeps the horizontal still-image cards.

## [0.56.1] - 2026-07-29

### Added

- New `watch_event_card.html` partial backing Recently Watched and
  Social Activity.

### Changed

- "Recently Watched" no longer dedupes by title - a binge now shows as
  separate cards, each using that episode's own still image.
- "Recently Watched" and "Social Activity" cards are now horizontal,
  matching an episode still's aspect ratio.
- "Social Activity" cards now show a small avatar and name pill in the
  top-left corner.
- Single-row carousels now fade to the page background at the right
  edge instead of hard-clipping the boundary card.

## [0.56.0] - 2026-07-29

### Added

- Three new Dashboard rows, replacing "Because you watched" (disabled,
  not removed): "Start Watching" (watchlist titles worth starting
  now), "Recently Watched", and "Social Activity".

## [0.55.2] - 2026-07-29

### Changed

- Dashboard "Up Next" now shows 4 cards instead of 3, wrapped in one
  full-width tile.
- Dashboard's footer stats bar is now wrapped in its own tile too.
- Replaced the dotted section dividers on the Dashboard with a plain
  thin line.

## [0.55.1] - 2026-07-29

### Changed

- Dashboard's "Up Next" cards: the release-day label now sits as a
  third line under the episode caption instead of on the card's far
  right.

## [0.55.0] - 2026-07-28

### Changed

- Redesigned the top of the Dashboard: removed the 4 stat tiles, day
  streak now shows as a pill, "Up Next" is its own full-width row,
  "Recommended to you" now renders as poster cards, Watchlist shows as
  many newest items as fit one row, and movies/shows/watch-time moved
  into a closing footer bar.

## [0.54.6] - 2026-07-28

### Changed

- Title detail page: added a bold divider dot and bolder styling
  between the release date and the runtime/season count.

## [0.54.5] - 2026-07-28

### Changed

- Title detail page: genres now render as individual colored badges
  instead of a comma-separated list.
- Dropped the redundant Ended/Cancelled/Ongoing text from the air-date
  row for shows, since that status is already shown as its own badge.

## [0.54.4] - 2026-07-28

### Changed

- Title detail page: "N seasons · N episodes" is now "N seasons (N
  EP)".

## [0.54.3] - 2026-07-28

### Fixed

- Moved a misplaced divider dot on the title detail page so it sits
  between the tags and the genre list, not between the tags
  themselves.

## [0.54.2] - 2026-07-28

### Changed

- Added a divider dot between the age rating and language tags on the
  title detail page.

## [0.54.1] - 2026-07-28

### Changed

- Split the title detail page's metadata into two rows to reduce
  clutter: age rating/language/genres in one row, release info in the
  row below.

## [0.54.0] - 2026-07-28

### Added

- Movie and TV/Anime detail pages now show release/air date info next
  to the title, with a status-aware summary for shows (first-aired
  date, full aired span, or scheduled premiere).

## [0.53.0] - 2026-07-28

### Changed

- Moved the Watched/Watchlisted "Display" preference into the Filters
  panel as a 3-way eye-icon toggle instead of Settings → Preferences.

## [0.52.2] - 2026-07-28

### Fixed

- The Filters dropdown (and the topbar's notification/friends/profile
  dropdowns) no longer closes itself the instant you click anything
  inside it.

## [0.52.1] - 2026-07-28

### Changed

- Genres, Year, Runtime, and Rating are now each their own row inside
  a "Discover" section; Language/Availability/Age Rating/Status
  collapse into an "Access" section.

### Fixed

- The Filters panel is now a dropdown popover instead of a sliding
  sidebar drawer, fixing blurry text rendering on Windows Chrome/Edge.

## [0.52.0] - 2026-07-28

### Changed

- Redesigned the Movies & TV/Anime Filters drawer into two collapsible
  "Discover"/"Access" sections, with Apply/Clear pinned to the bottom
  while scrolling.
- Moved the "Display" controls out of the Filters drawer into Settings
  → Preferences as a persisted per-profile preference.

## [0.51.0] - 2026-07-27

### Added

- Anime title pages now show a MAL score badge, the native Japanese
  title, and the studio/source material alongside TMDB's own details.

## [0.50.0] - 2026-07-27

### Added

- Anime episodes now show a Filler or Recap badge in the episode
  browser, sourced from Jikan (an unofficial MyAnimeList API).
- The sidebar now credits TMDB and Jikan/MyAnimeList as data sources.

## [0.49.0] - 2026-07-27

### Added

- A list's own creator can now share/unshare it with the household at
  any time instead of only at creation.

### Changed

- Dragging a title to reorder a list now reorders live as you drag,
  with a smooth slide animation.

## [0.48.1] - 2026-07-27

### Fixed

- A stray developer comment above the Lists detail page was rendering
  as visible text at the top of the page.

## [0.48.0] - 2026-07-27

### Added

- Lists gained the same All/Movies/TV/Anime toggle and Filters drawer
  as History, plus a "Manual order" sort option.
- Titles in a list can now be manually reordered by dragging them
  (while unfiltered).
- The instance owner can feature any shared list on the Dashboard,
  surfacing it in a new "Featured Lists" rail.

## [0.47.1] - 2026-07-27

### Fixed

- History's Filters button now shows a live active-filter dot.
- Switching the All/Movies/TV/Anime toggle no longer silently drops an
  applied Period/Sort filter.

## [0.47.0] - 2026-07-27

### Added

- History gained a search box next to the All/Movies/TV/Anime toggle.
- History's Period and Sort dropdowns moved into a Filters drawer.
- The Sort filter gained "Most watched"/"Least watched", ranking
  titles by play count.

## [0.46.0] - 2026-07-27

### Added

- The notifications panel gained a "Clear all" action alongside "Mark
  all read".

### Changed

- The notifications panel is slightly wider.

## [0.45.0] - 2026-07-27

### Added

- TV shows and anime now get the same "watched ×N" rewatch counter
  movies already had, based on the least-rewatched episode.
- Clicking into any untracked movie/show/anime now shows the same
  Lists chip picker a tracked title's page uses.
- The episode browser now shows each episode's own runtime, and the
  season's total runtime.

## [0.44.1] - 2026-07-27

### Fixed

- The Year/Runtime/Rating range sliders' handle-crossing fix from
  0.44.0 didn't actually work in practice; fixed properly by binding
  each handle's min/max to the other's live value.
- The Display panel's "Dim" opacity was too subtle; lowered further.

## [0.44.0] - 2026-07-27

### Added

- The Movies & TV/Anime filter panel gained Availability, Status
  (TV/Anime only), and a Display section controlling how
  already-watched/watchlisted titles show up in results.

### Fixed

- The Year/Runtime/Rating range sliders let you drag one handle past
  the other, producing an inverted range; each handle now clamps
  against the other.

## [0.43.0] - 2026-07-26

### Added

- Title detail pages now show an age rating badge next to the language
  badge.
- The Movies & TV filter panel has an Age Rating filter (movies only).

### Fixed

- Anime browsing could surface explicit content; browsing now excludes
  TMDB's hentai/ecchi/adult keyword tags server-side. This reduces but
  doesn't guarantee against it, since some titles carry no matching
  tag.

## [0.42.0] - 2026-07-26

### Added

- Search now tolerates typos via a spelling-corrected retry merged in
  behind direct results.
- Search now understands a trailing year to disambiguate a same-named
  movie/show.
- The search results page has an All/Movie/TV/Anime tab filter.

### Changed

- Added a new dependency, `pyspellchecker`, for the typo-correction
  above.

## [0.41.0] - 2026-07-26

### Changed

- Reworked the title detail page for mobile: the poster/title header
  now stacks instead of squeezing side by side, episodes render as a
  compact row, the rating control shrinks and wraps, and content
  padding is reduced.

## [0.40.0] - 2026-07-26

### Added

- A search button now shows up on mobile/tablet, dropping a full-width
  search bar under the header.

### Fixed

- The topbar's icon cluster no longer drifts to the middle of the
  header on mobile.
- Tightened the gap between the topbar's icons on mobile/tablet.

## [0.39.1] - 2026-07-26

### Fixed

- A show watched to completion entirely through the episode browser
  now correctly shows the green watched checkmark on poster cards.

## [0.39.0] - 2026-07-25

### Added

- The episode browser can now mark a whole season, or a whole show, as
  watched in one click.
- The season picker is now a custom dropdown showing every season's
  own TMDB rating.

### Changed

- A show's title page no longer has the single "+ Mark as Watched"
  header button a movie gets; shows use the new season/whole-show
  actions in the episode browser instead.

## [0.38.0] - 2026-07-25

### Added

- TV/anime episode tiles now show TMDB's own rating for that episode,
  and the season header shows the average.

### Changed

- The episode browser now shows up on a TV/anime title's preview page
  too, read-only until the title is added to your library.

## [0.37.0] - 2026-07-25

### Changed

- The topbar's Friends dropdown "Active X ago" badge now reflects real
  app usage (`Profile.last_seen_at`) instead of last watch timestamp,
  which could be a backdated import. **New migration** - run it as
  usual on upgrade.
- The title detail page's "Watched" header button now opens the same
  rewatch/undo/history menu the poster card's watched button has.

## [0.36.0] - 2026-07-25

### Added

- The poster card's watched checkmark now shows a "×N" play-count
  badge once watched more than once.
- Clicking an already-watched title's checkmark now opens a menu (view
  plays, watch again, remove last/all watched) instead of silently
  logging another play.
- The History page can now be filtered to a single title via
  `?title=<id>`.

## [0.35.1] - 2026-07-25

### Changed

- Constrained and centered the Settings page instead of leaving it
  hugging the left edge with a large empty gap on wide screens.

## [0.35.0] - 2026-07-25

### Changed

- Merged My Profile, Settings & Import, and Admin Dashboard into a
  single Settings page with a left sidebar, switching between sections
  instantly.
- The "share my activity" privacy toggle moved from its own card into
  the Account tab.

## [0.34.1] - 2026-07-24

### Changed

- Dropped the "self-hosted" subtitle next to the SPOOL wordmark and
  sized the wordmark up slightly.

## [0.34.0] - 2026-07-24

### Changed

- Removed the "AI Pick" Gemini mood-search box from the Dashboard,
  since it needed a configured API key to do anything.
- "Recommended to you" is now its own standalone section with poster
  art, sender avatar, a relative timestamp, and a one-click "+ Add to
  Watchlist" action alongside dismiss.
- Adding a recommended title to the Watchlist no longer dismisses the
  recommendation - it stays pending until the title is actually
  watched.

## [0.33.1] - 2026-07-24

### Fixed

- Docking "Up next" beside the Watchlist carousel broke horizontal
  scrolling for large watchlists; constrained the column so the
  carousel scrolls in place again.

## [0.33.0] - 2026-07-24

### Changed

- Reorganized the Dashboard into purpose-driven sections separated by
  a visible divider.
- Merged "What should I watch?" and "Recommended to you" into a single
  AI Pick module.
- Removed "Recently added to lists", which duplicated the Watchlist
  row above it.
- The "Watching" section now disappears entirely when nothing's in
  progress.
- "Up next" now sits docked beside the Watchlist carousel.

## [0.32.7] - 2026-07-24

### Changed

- The poster card action bar's "marked" state now shows a tinted
  background pill behind the icon (green for watched, amber for
  on-a-list) instead of only a color change.

## [0.32.6] - 2026-07-24

### Changed

- The poster card action bar is now opaque dark gray and sits below
  the poster instead of floating translucent over the art. Removed the
  redundant title caption that used to sit on the poster.

## [0.32.5] - 2026-07-24

### Changed

- Poster cards traded their floating circular icon buttons for a
  full-width flat action bar along the poster's bottom edge.

## [0.32.4] - 2026-07-24

### Changed

- Stats' Peak Hours widget now has a caption explaining what its
  counts mean, and a hover tooltip on each number.

## [0.32.3] - 2026-07-24

### Fixed

- TV/anime watch time was silently undercounted whenever TMDB's
  show-level episode length was missing (common for anime and foreign
  shows). Added a fallback that pulls each episode's own runtime from
  TMDB's season/episode endpoint. **Re-run
  `python manage.py backfill_completion`** if your TV/anime total
  watch time looks too low.

## [0.32.2] - 2026-07-24

### Changed

- Reverted the SPOOL logo back to its single-line layout, removing the
  live clock.
- Moved the topbar's vertical divider to sit between the logo and the
  search bar.

### Fixed

- Topbar's center nav pills were visibly off-center; rebuilt the
  header as a 3-column grid so the center column is genuinely
  centered.

## [0.32.1] - 2026-07-24

### Changed

- Desktop topbar's profile trigger is now a pill (avatar, name,
  chevron) instead of a bare avatar circle.

## [0.32.0] - 2026-07-24

### Changed

- Redesigned the desktop topbar's nav into a centered pill/segmented
  control, with a plain rounded search bar and a live clock under the
  logo.

## [0.31.3] - 2026-07-22

### Changed

- Neutral secondary buttons switched from a bordered/outlined look to
  a soft filled style.

## [0.31.2] - 2026-07-22

### Changed

- Moved Notifications and Privacy from Settings & Import to My
  Profile.

## [0.31.1] - 2026-07-22

### Added

- Settings & Import: a "Sync now" button on Trakt/Simkl for an
  immediate one-off sync.
- Admin Dashboard: profiles can now be demoted back from owner to
  member.

### Changed

- Admin Dashboard's Profiles card: the Promote/Remove text links are
  now icon buttons with tooltips.

## [0.31.0] - 2026-07-21

### Added

- Settings & Import: a personal Timezone dropdown, so household
  members in a different timezone see their own local times.
- Admin Dashboard: an Activity Log recording profile
  creation/removal/promotion, and a "Promote" control for owner-level
  access.
- My Profile: a Danger Zone with self-service account deletion for
  Members.

### Changed

- Settings & Import's "Import & Export" card is renamed to "Connected
  Apps".
- Trakt/Simkl's "Connect" button is disabled with an explanatory note
  when the server owner hasn't configured credentials yet.
- Moved the version footer from Settings & Import to Admin Dashboard's
  Server card.

## [0.30.0] - 2026-07-21

### Added

- My Profile: an optional bio field, a "Member since" date, and
  Trakt/Simkl connected-status badges.
- My Profile: a live thumbnail preview of a chosen photo before
  saving.
- Change password: a show/hide toggle on all three password fields.

### Changed

- My Profile's "Remove" photo button is now a red trash-can icon.

## [0.29.8] - 2026-07-21

### Changed

- Moved the desktop topbar's search bar back next to the logo and
  widened it slightly.

## [0.29.7] - 2026-07-21

### Changed

- The desktop topbar's search bar now shows a search icon and a
  divider before the input text.

## [0.29.6] - 2026-07-21

### Changed

- Reordered the desktop topbar: the search bar now sits between the
  nav links and the icon cluster.

## [0.29.5] - 2026-07-21

### Fixed

- Topbar's icon cluster sat left-of-center on mobile instead of
  hugging the right edge.

## [0.29.4] - 2026-07-21

### Fixed

- Topbar's Notifications and Friends dropdowns ran off the left edge
  of the screen on mobile; switched to viewport-clamped positioning.
- Several discover/similar grids showed only a single oversized card
  per row on mobile; added a smaller mobile-first floor width.
- Calendar's month grid was cramped and illegible on mobile; cells
  below `sm:` now show a single presence dot instead of thumbnails.

## [0.29.3] - 2026-07-21

### Fixed

- Uneven spacing between the topbar's bell/Friends/avatar icons.

## [0.29.2] - 2026-07-21

### Added

- History's day-group headers now show total watch time next to the
  item count.

## [0.29.1] - 2026-07-21

### Changed

- The topbar's household-member avatar circles are now a single
  Friends icon that opens a dropdown listing each person's avatar,
  name, and last-active time.

## [0.29.0] - 2026-07-20

### Added

- The detail page's "Mark as Watched" header button is now a real
  watched/unwatched status toggle instead of a static call-to-action.
- A not-yet-tracked preview page now offers "Mark as Watched"
  independently of "Add to Watchlist".

## [0.28.1] - 2026-07-20

### Changed

- Redesigned the title detail page's Lists and Recommend To cards with
  filled/outlined chip toggles and real profile avatars.

## [0.28.0] - 2026-07-20

### Fixed

- Recommending a title no longer requires adding it to a watchlist
  first.
- Sending a recommendation now actually notifies the recipient via the
  header bell.
- Discovery grids now correctly show the watched checkmark and list
  membership for a title you've already watched or listed elsewhere.
- Marking a title watched again once it's already marked now asks for
  confirmation first.
- Replaced the browser's native confirm popup with a styled in-app
  dialog everywhere the app asks for confirmation.

## [0.27.1] - 2026-07-20

### Removed

- The topbar's non-functional "+ Add title" button, superseded by the
  search bar.

## [0.27.0] - 2026-07-20

### Added

- Profile pictures: My Profile now has a photo uploader that takes
  priority over the color-circle avatar everywhere one is shown.
- New profiles now get a random starting avatar color instead of a
  shared default.
- The navbar avatar circles are a bit bigger.

### Fixed

- Added a missing default file-storage backend, discovered while
  adding the avatar-upload feature above.

## [0.26.1] - 2026-07-20

### Added

- "Last 30 days" now gets its own Combined row, matching "All time",
  on both the Stats page and the profile popup.

## [0.26.0] - 2026-07-20

### Added

- Send a household member a movie/TV/anime recommendation via a
  "Recommend to" card on a title's page. It shows up on their
  Dashboard until watched or dismissed, and you get notified once they
  watch any part of it.

## [0.25.0] - 2026-07-19

### Added

- History's binge-group tiles now open a dropdown listing every
  episode in the group, each with its own delete action.

### Changed

- History's poster tiles are slightly bigger.

## [0.24.1] - 2026-07-19

### Fixed

- Activity's per-row explanatory comment was leaking onto the page as
  literal text above every entry.

## [0.24.0] - 2026-07-19

### Changed

- Activity is back to being a lightweight household glance: a group
  now shows only its collapsed summary line, with full episode-level
  detail left to History.
- Each row now carries a left-border color by activity type.

### Fixed

- A binge summary could silently merge two real, hours-apart viewing
  sessions into one group; consecutive watches now need to be within 6
  hours of each other to stay grouped.

## [0.23.0] - 2026-07-19

### Added

- Spool now tells you when a newer version is out via a notification
  and a Settings banner, both linking to the GitHub changelog.
  Owner-only, and self-correcting once you upgrade.

## [0.22.0] - 2026-07-19

### Added

- A "Because you watched X" discovery row on the Dashboard, using
  TMDB's own recommendations for your most recently watched title.

### Fixed

- "Recently added to lists" no longer duplicates the Watchlist
  carousel above it; it now only shows adds to custom lists.
- Dashboard's "Total watch time" stat now matches the Stats page's own
  watch-time format.

## [0.21.0] - 2026-07-19

### Added

- The navbar search box now actually works - type and press Enter to
  jump to a results page covering both your library and TMDB.
- A "What should I watch?" box on the Dashboard, powered by Gemini and
  optional/bring-your-own-key per profile.

## [0.20.0] - 2026-07-19

### Added

- Sync Log now surfaces problems: a banner appears when a provider's
  syncs are consecutively failing, with a direct reconnect link when
  it looks auth-related.
- Error messages can now be expanded into a full, copyable block
  instead of a truncated hover tooltip.
- Status now pairs a check/x icon with the existing color.
- Failures under a second get a "fast fail" badge, usually indicating
  an auth problem rather than a timeout.

## [0.19.0] - 2026-07-19

### Fixed

- Trakt/Simkl syncs now recover from an expired or revoked access
  token by refreshing it and retrying, instead of failing every run
  forever. Requires the account's original redirect URI; accounts
  connected before this ships fall back to manual reconnect until
  reconnected once.
- `generate_release_notifications`'s nightly task no longer crashes on
  its return statement.

## [0.18.0] - 2026-07-19

### Added

- Settings → Danger Zone: "Clear watch history" wipes every watch
  event/rating for your profile; each connected provider also gets a
  "Disconnect & wipe" action. Both only ever touch your own profile's
  watch data.

## [0.17.0] - 2026-07-19

### Added

- In-app notifications: a bell in the header with an unread badge and
  a dropdown feed, covering new episode/season alerts, calendar
  reminders, and Trakt/Simkl sync failures - each with its own toggle
  in Settings → Notifications.
- Settings & Import: "Import your history" is now "Import & Export",
  adding CSV/Trakt-JSON export.
- A new Privacy card: a "Show my activity to other profiles" toggle -
  when off, your watches, ratings, and list-adds are left out of the
  household Activity feed entirely, not just unlabeled.
- Appearance gained a default landing page preference and a preferred
  language filter default.
- A "Collections" tab on the Movies & TV page - browse movie
  franchises, derived from what's currently popular on TMDB. Movie
  only, turned off by default for now.
- The member-profile popup now shows real stats (streak, watch-time
  breakdown, genre chips) instead of a handful of plain boxes.
- The Stats and History pages can now be viewed scoped to any
  household profile (`/profile/<id>/stats/`, `/profile/<id>/history/`),
  read-only for others.
- The Watchlist is now a real, auto-managed watchlist: a title comes
  off it automatically once finished, the same behavior Trakt and
  Simkl have. Existing installs get their current "Watchlist" list
  flagged automatically via a data migration.

### Changed

- Added proportional breathing room to the main content area on
  desktop/tablet.

### Fixed

- Watching every episode of a show manually via the episode browser
  now correctly updates its completed status, matching Trakt/Simkl
  sync and CSV import.

## [0.12.0] - 2026-07-17

### Changed

- Reworked the app's primary navigation: the sidebar is now a
  mobile-only drawer, and desktop/tablet get nav links folded into the
  header as a single row. The SPOOL logo now links back to the
  dashboard on every screen size.

## [0.11.0] - 2026-07-17

### Added

- A "mark as watched" button on each episode tile in the episode
  browser, logging a `WatchEvent` for that specific episode.

## [0.10.1] - 2026-07-16

### Fixed

- Restored the backdrop's "Directed by X" text alongside the Cast row
  entry, which shouldn't have been removed in 0.10.0.

## [0.10.0] - 2026-07-16

### Added

- Title detail pages for TV shows/anime now have an episode browser: a
  season dropdown and a grid of episode tiles with a checkmark on
  episodes you've already watched.

### Changed

- The director now appears as the first entry in the Cast row instead
  of small text overlaid on the backdrop image (movies only).

## [0.9.3] - 2026-07-16

### Fixed

- Removed a faint white border baked into poster images that showed up
  as an obvious pale rim on bright/light-colored posters.

## [0.9.2] - 2026-07-16

### Changed

- Watch activity's heatmap now fills the full width of its card
  instead of a fixed-pixel-size grid.
- The year selector next to it is now a dropdown instead of a row of
  tabs.

## [0.9.1] - 2026-07-16

### Fixed

- "Your top genres" showed illegible truncated labels for minor
  genres; labels are now suppressed below a minimum share.

## [0.9.0] - 2026-07-16

### Added

- `backfill_genres` management command - a one-time pass over existing
  titles to fetch and attach genre data.

### Changed

- Release years is temporarily disabled ("Coming soon") while its
  underlying data gets double-checked.

### Fixed

- "Your top genres" always showed "No genre data yet", since no import
  path had ever fetched genre data. Genre-fetching is now wired into
  all import paths via TMDB.

## [0.8.0] - 2026-07-16

### Added

- Redesigned Stats' genre panel into a full-width "Your top genres"
  section: a single segmented bar with MOST/LEAST callouts and a
  toggle between sizing by title/episode count or by total watch time.
- Release years is now its own tile.

### Changed

- The Movies/TV Shows/Anime genre-type selector moved from plain text
  tabs to pill buttons.

## [0.7.2] - 2026-07-16

### Changed

- The hover/default readout under the "Split by type" pie now shows
  just the percentage, dropping the redundant duration.

### Fixed

- Split by type's pie was rendering with its edge visibly clipped;
  pulled the radius in slightly.

## [0.7.1] - 2026-07-16

### Changed

- Split by type is a full pie again (no center hole), rebuilt as three
  filled SVG wedges. The hover readout moved below the chart.

## [0.7.0] - 2026-07-16

### Added

- Stats' "Split by type" donut is now interactive: hovering a slice
  pops it outward and shows its own readout in the center hole.

### Changed

- Rebuilt the donut as three individually-hoverable SVG arcs. The
  legend moved to one horizontal row, each entry also
  hoverable/tappable.

## [0.6.7] - 2026-07-16

### Changed

- Refined Stats' row-alignment: row 2's outer boxes are now equal
  width with a narrower middle box; row 3 is a plain equal three-way
  split.

## [0.6.6] - 2026-07-16

### Changed

- All three Stats rows now share the same column-width ratio, so box
  edges line up cleanly across rows.

## [0.6.5] - 2026-07-16

### Changed

- Stats' top row (streak / Last 30 days / All time) is now one
  combined bordered card with thin divider lines instead of three
  separate boxes.

## [0.6.4] - 2026-07-16

### Added

- Calendar sidebar now keeps showing a release for 30 days after it
  airs instead of dropping it the instant its release time passes.

### Changed

- Clicking a calendar date with releases now also highlights that
  date's matching sidebar entry.

## [0.6.3] - 2026-07-16

### Fixed

- Navigating the Calendar to any past month always rendered an empty
  grid, even for months that had releases; the grid now queries the
  specific month being viewed.

## [0.6.2] - 2026-07-16

### Changed

- Calendar sidebar's date groups are now styled to match History's own
  day-group header, with today's date tinted primary.

## [0.6.1] - 2026-07-16

### Fixed

- Clicking a date on the Calendar now visibly stays selected until you
  click a different date.

## [0.6.0] - 2026-07-15

### Changed

- History's binge-group tile no longer expands into a dropdown; the
  episode list is now a single always-visible segmented timeline bar
  with a hover tooltip per segment.

## [0.5.4] - 2026-07-15

### Changed

- Reverted the collapsed sidebar's icon back to a plain "S" letter, in
  its own centered row.

## [0.5.3] - 2026-07-15

### Fixed

- The collapsed sidebar's icon was cramped into too little space; it
  now has its own centered row at full size.

## [0.5.2] - 2026-07-15

### Added

- A real browser tab icon (favicon + apple-touch-icon).

### Changed

- The collapsed sidebar's brand mark is now the same app icon used for
  the favicon, sized as a proper small badge.

## [0.5.1] - 2026-07-15

### Changed

- History's binge-group tile now shows total watch time on the card
  itself, not just the episode count.
- The expanded episode list was redesigned from table-like rows into
  wrapping, lighter pill chips.

## [0.5.0] - 2026-07-15

### Added

- History's tiles can now be removed in bulk via a "Select" toggle and
  a floating "N selected · Delete selected" bar. A binge-group tile's
  checkbox stands in for every episode in it.

## [0.4.0] - 2026-07-14

### Added

- Three new Stats panels: "Daily breakdown" (7-day bar chart), "Daily
  average" (with a delta vs. the preceding period), and "Peak hours"
  (lifetime distribution by time of day).

## [0.3.4] - 2026-07-14

### Changed

- The streak/stats box now sits in the same row as "Last 30 days" and
  "All time", visibly wider than the other two.

### Fixed

- Stats page's bottom row wasn't respecting its intended column-width
  ratio due to a CSS Grid min-width quirk; fixed by giving every grid
  item `min-w-0`.

## [0.3.3] - 2026-07-14

### Fixed

- Extended the 0.3.1 badge restyle to History's tiles too, so every
  badge type now matches.

## [0.3.2] - 2026-07-14

### Changed

- Stats page reorganized: "Genres & release years", "Split by type",
  and "Watch activity" now sit side by side in one row.

## [0.3.1] - 2026-07-14

### Fixed

- The MOVIE/TV/ANIME badge on poster cards was low-contrast and
  blended into the poster art; restyled to match the rating badge.

## [0.3.0] - 2026-07-14

### Added

- Discover grid poster tiles now get the same watched/add-to-list
  quick actions as library poster cards, materializing the title on
  first click.

### Fixed

- Poster cards could render at wildly inconsistent sizes due to a
  template filter bug; fixed the width fallback.
- Strengthened the bottom-of-poster gradient so action buttons stay
  legible against bright poster art.

## [0.2.1] - 2026-07-14

### Fixed

- The poster card list-picker popover rendered overlapping/garbled on
  small cards; now positioned via the button's actual screen
  coordinates.
- The sidebar could render fully off-screen at certain browser widths
  due to a breakpoint mismatch.

## [0.2.0] - 2026-07-14

### Added

- Poster cards now have a persistent quick-action bar (mark as
  watched, or add/remove from any list) without leaving the grid.
  Cards are also a bit bigger and grids a bit denser.

### Fixed

- A width-override meant to defer poster card sizing to its grid never
  actually worked due to a template filter issue.

## [0.1.0] - 2026-07-14

First tracked release - baseline for version tracking itself, covering
everything shipped so far.

### Added

- Milestone celebration banner on the Dashboard and warmer empty-state
  copy across Dashboard, Calendar, History, and Activity.
- Redesigned title detail rating control: a single draggable fill
  gauge instead of ten individual stars.
- Film-strip perforation accents on the title detail hero and
  Dashboard header, and heavier icon stroke weight across the
  sidebar/topbar.
- An Ongoing/Ended/Cancelled status badge on the title detail hero,
  sourced from TMDB.
- Calendar and Dashboard's "Up Next" now actually populate with
  upcoming episodes, season premieres, and movie release dates.
- App version, shown in the sidebar footer and on the Settings page.

### Fixed

- Calendar/Up Next were scoped to a status nothing in the app ever
  actually set; broadened to also cover plain watch history.
