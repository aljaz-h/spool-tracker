← [Back to README](../README.md)

# Importing your data

## Connecting Trakt / Simkl / WeTrakr / Nuvio / TMDB / MyAnimeList / AniList / Kitsu

### Trakt / Simkl / WeTrakr

1. Register an application with the provider:
   - Trakt: create an app at [Trakt's API settings page](https://trakt.tv/oauth/applications).
   - Simkl: create an app at [Simkl's developer settings page](https://simkl.com/settings/developer/).
   - WeTrakr: get an app at [wetrakr.com/profile/settings/api](https://wetrakr.com/profile/settings/api) (apps are
     added on request during their testing phase - ask on their Discord). It
     lists your `client_id` and `client_secret`. For WeTrakr the
     `client_id` is enough: **Connect** uses WeTrakr's device sign-in, which
     needs no redirect URI (so it also works on a home network). Step 2
     below only matters for the backup way.
2. Set the app's redirect URI to exactly what Spool will send — scheme,
   host, port, and trailing slash all have to match character-for-character,
   since OAuth2 redirect URIs are matched exactly, not just by origin:
   - **Running behind a reverse proxy with a real domain** (the
     `docker-compose.prod.yml` / Nginx Proxy Manager setup):
     `https://<your-domain>/import/trakt/callback/` (`/import/simkl/callback/`
     for Simkl, `/import/wetrakr/callback/` for WeTrakr). This requires
     `DJANGO_ALLOWED_HOSTS` to include that domain and
     `DJANGO_CSRF_TRUSTED_ORIGINS=https://<your-domain>` in `.env` — see
     [Configuration](CONFIGURATION.md). Spool trusts the
     proxy's `X-Forwarded-Proto` header to know the original request was
     HTTPS even though the proxy forwards to it over plain HTTP internally;
     without that, it would generate an `http://` redirect_uri that won't
     match what you registered.
   - **No reverse proxy, accessing directly by host:port**:
     `http://<your-host>:<WEB_PORT>/import/trakt/callback/`. `localhost` and
     `127.0.0.1` are different strings to the provider even though they're
     the same machine — use whichever one you'll actually browse Spool
     through, consistently.
3. Put the client ID/secret in `.env` and restart the web service:
   `docker compose up -d --force-recreate web`
   **WeTrakr's Connect** shows a short code and an **Open WeTrakr** button,
   which opens wetrakr.com/activate with the code filled in (on another
   device, open that page and type the code). Press **Allow** there and
   Spool finishes by itself; there is nothing to paste. The code lasts about
   10 minutes; if it runs out, is denied, or WeTrakr says there were too
   many tries (5 new codes every 15 minutes), the row says so and offers
   **Try again**. The old way is still there as a backup: **Use the other
   way** (at the end of the code's help text, or next to Try again) cancels
   the code and shows an **Open WeTrakr** button for WeTrakr's approval
   page instead. With the out-of-band `urn:ietf:wg:oauth:2.0:oob` Redirect
   URI, WeTrakr then shows a code, and the box to paste it is already
   there in Spool. **Cancel** goes back to the plain row.

   If WeTrakr ever refuses Spool's sign-in for good (you disconnected
   Spool on WeTrakr, or it went unused for 180 days), syncing stops and the
   WeTrakr card says **Signed out** with a **Connect again** button. You
   get one notification about it. Connecting again keeps every setting.
4. Settings → Connected apps → Connect. Connecting does **not** start reading your
   history: it first asks what Spool may do with the account (below). If you
   choose to import, a scan takes you to **Import Review** (the same page
   CSV/JSON/ZIP imports use) to select what to bring in before anything's
   written, and a daily background sync (04:00 server time, adjustable)
   keeps the history up to date afterward. Reconnecting an already-connected
   account skips review and syncs immediately if it is set to import, same
   as it always has; **Review full import** (next to **Sync now**) runs
   another reviewed import on demand without touching the scheduled sync.

**Sync direction.** Every connected service has a **Sync** setting on its
card in Settings → Connected apps, chosen when you first connect and
changeable any time:

- **Import into Spool** - what Spool has always done: new watches, ratings
  and lists are pulled in on the schedule. Nothing is sent back.
- **Connected, not syncing** - the account stays connected but nothing moves
  in either direction, so connecting can never touch your Spool history.
  The schedule and the Sync now / Review full import buttons are hidden.
- **Send from Spool** and **Both ways** appear only for a service Spool can
  send data to. That is **WeTrakr** (see below); the others import only.

**Sending to WeTrakr.** Choose *Send from Spool* (or *Both ways*) on the WeTrakr
card and Spool shows a **preview first**: how many movies, episodes and shows
it would send, with examples. Nothing leaves Spool until you confirm it there;
after that the daily sync (and **Send now**) carries only what is new. Your
watch history is what is sent, and these rules keep it safe:

- Anything your WeTrakr account has already watched is left alone (Spool uses
  WeTrakr's "do not re-count" mode), so a full re-send can never inflate your
  counts.
- Watches that came *from* WeTrakr are never sent back to it.
- Each watch is sent once - Spool remembers what it sent. By default,
  rewatches and whole-show watches are not sent (WeTrakr logs a title once),
  and a title WeTrakr cannot identify from its ids is skipped. The options
  below change that, one at a time.
- Nothing is ever deleted or changed on WeTrakr: removing something in Spool
  does not remove it there.
- A send that hits WeTrakr's daily request limit simply carries on the next
  day. Sends are logged in Settings -> Logs as "Send · WeTrakr".

Turning sending off clears the go-ahead (and the review of the options below),
so turning it on again asks to review first.

**Sending more than first watches.** The preview page has a switch for each of
these, all **off by default** - with all of them off a send behaves exactly as
described above. Switching one on adds it to the preview (which then shows how
much it would send) and it is used only after you confirm it there; the daily
send of first watches carries on meanwhile. Switching one off stops it at once,
and what was already sent stays on WeTrakr.

- **Include rewatches.** Each rewatch is sent as an extra play (WeTrakr's
  `allow_rewatch=true`), in requests of their own after all first watches.
  Sending a play twice would count it twice, so a rewatch counts as sent only
  when WeTrakr's answer settles it: it names the play, or its counts cover
  every rewatch sent (all added, or all "existing"; an "Already added!" error
  counts as already there). If the answer cannot say - a timeout, a server
  error, or a mix of added and existing - the rewatch is marked **not
  confirmed**. A little after the send, Spool looks them up in WeTrakr's own
  history (compact pages of 5,000 plays, within the daily limit). Spool's
  watches of a title are paired one to one with WeTrakr's plays of it, so
  three watches need three plays: the same second first, then the closest
  within the hour, then the closest on the same day (in UTC or in your own
  timezone). A play found any of
  these ways counts as already there - for example one imported into WeTrakr
  from a Spool export with another time - and is never sent again. One that is
  missing (the movie or episode is on WeTrakr, but not on that day) is only
  listed; one Spool can't tell is listed as unclear. Neither is sent by
  itself, also not by the scheduled run. **See them** on the card shows how
  many are already there, missing and unclear, with the titles; **Send the N
  missing** there sends the missing ones, and only those the page showed.
  **Check again** runs the check by hand. A rewatch Spool never sent is
  looked up the same way just before it goes (the history is read once a
  send at most, only when there are rewatches to send): already there, it
  is marked and not sent; not there, it goes as usual. If the history
  can't be read in full, the rewatches wait for the next send. Turning this on
  for an account that already sent its history re-reads the rewatches Spool
  skipped before and previews how many would go.
- **Send whole-show watches.** A show marked watched as a whole (no episodes
  logged) is sent as all the episodes Spool knows for it (not specials), at the
  time of that watch, as a first watch. WeTrakr also accepts a show-level
  "watched" write, but that records the status without plays, so it would not
  bring the counts level; Spool sends the episodes instead. A show Spool has no
  episode list for is not sent.
- **Look up missing IDs.** Before a title is given up on, Spool searches TMDB
  for its name and year and keeps the id on the title if the name, year and
  type match **exactly**; anything less stays unidentified. Titles that still
  cannot be identified are listed on the preview page (and counted on the card)
  so they can be fixed by hand.
- **Send ratings.** Your ratings of movies, shows and seasons. Spool keeps a
  show's rating on its latest rated watch (usually an episode) and cannot tell
  it from an episode rating, so a show gets one rating, the latest of its
  watches, and episodes are not rated one by one. WeTrakr rates 0 to 10 and
  Spool 1 to 10, so ratings go as they are. A rating is sent once and again
  only if you change it. **WeTrakr replaces a rating it already has**, so a
  rating you gave on WeTrakr itself is overwritten. Ratings that came from WeTrakr are not sent back.
- **Send Watchlist.** Titles on your Watchlist go to WeTrakr's "planning" list.
  Moving a title between WeTrakr's tracking lists takes it out of the old one,
  so a title Spool has any watch of is never sent, to be sure a watched title
  is never moved back to planning. Spool cannot see
  WeTrakr's own lists in push-only mode, so a title you already track on
  WeTrakr (watching, on hold, dropped) and that Spool has no watch of **does
  move to planning**; that is why this option is off by default.
- **Send lists.** Each of your own lists (not the Watchlist) becomes a
  **private** list on WeTrakr with the same name, and its titles are added. A
  list is looked up by exact name first, so a repeat never makes a copy.
  WeTrakr's free plan allows 5 lists of 250 items; beyond that the items are
  marked as not sent (the same goes for a sixth list on the
  free plan: it is skipped and not asked for again).

All of these use the same daily request budget as everything else, and carry on
the next day if it runs out. They are one-way and additive.

Accounts connected before this setting existed keep importing exactly as
before. Switching a service to "not syncing" stops its scheduled sync and
abandons an import review that was not yet confirmed; what was already
imported stays.

**Caveat:** the OAuth flow itself (authorization redirect, token exchange)
follows each provider's documented API shape, but the history-sync response
parsing — especially Simkl's and WeTrakr's — was written against
documentation rather than a live account, since this project was built
without real developer credentials to test against (WeTrakr's was last
checked against its published API reference on 29 October 2026). Do a small
test sync first and spot-check a few titles/episodes before trusting a full
history import.

**WeTrakr's daily quota:** WeTrakr's free plan caps a connected account at
1000 API requests/day (reset at midnight UTC) — VIP accounts get 50,000. On
top of that your **app key** has its own daily budget shared by every account
connected to your Spool: a develop key is small (1,000-2,000 requests a day,
whichever your app's page on WeTrakr shows), a production key gets 300 per
connected user (minimum 4,000) and is granted on request. Spool paces itself
to 900 a day by default; once you have a production key, raise
`WETRAKR_APP_QUOTA_PAUSE_AT` in `.env` to match. Spool checks which plan an account is on right before
a scan starts, and self-paces to stay under a free account's limit rather
than racing it. If a first-time import is large enough that it can't finish
within one day's quota, it **pauses automatically partway through** — Import
Review shows "Paused — waiting for quota" with how much has been checked so
far, and a background job resumes it right after the quota resets, continuing
from exactly where it left off rather than starting over. Nothing is lost
and no action is needed; this can take a few days in a row for a very large
free-tier history. A routine (already-connected, incremental) daily sync
that hits the quota mid-run simply retries the same small delta on its next
scheduled run, the same as if nothing had happened.

**Getting ratings, Watchlist and lists from WeTrakr.** By default only watch
history comes in. On the WeTrakr card (when it is set to *Import into Spool* or
*Both ways*), **Get ratings, Watchlist and lists** opens a page with three
switches, all off by default. **Get ratings** brings movie, show and season
ratings. **Get watchlist** brings WeTrakr's planning list into your Watchlist.
**Get lists** brings your WeTrakr lists in as private Spool lists. Each person
chooses **Once** (for moving to Spool) or **Keep in sync** (new things come in
on every sync). **Check what would come in** reads WeTrakr and shows how many
items are new, already in Spool, or not found, with the titles that weren't
found listed. Nothing is added until you press **Bring these in**. The rules:

- Only adds. A title you already rated in Spool keeps its score, and so does
  a season rating or a list item. Removing something on WeTrakr removes
  nothing here, and running it again adds nothing twice. Something you
  removed in Spool after it came in (or after Spool sent it) stays removed:
  the preview counts it as "removed in Spool (left out)". A new score given
  on WeTrakr later does come in.
- Spool keeps a rating on a watch, so a WeTrakr rating goes onto your latest
  watch of that title that has no rating. A title you haven't watched in
  Spool isn't given a made-up watch: it is listed as "not watched in Spool"
  instead. WeTrakr rates 0 to 10 with one decimal. Spool's 1 to 10 is rounded
  half up from it (8.5 becomes 9), and a 0 stays on WeTrakr. Episode ratings
  are only counted, because Spool rates shows and seasons.
- Titles you have already watched are left off the Watchlist.
- A list goes into the Spool list Spool itself sent to WeTrakr, if any.
  Otherwise it goes into your list with the same name (never one shared
  with your household), or a new private list. Only a private WeTrakr list
  is linked for *Both ways*: Spool never adds items to a public WeTrakr list
  it brought in. A list that WeTrakr locked because the account is over the free
  plan's list limit can't be read; the preview names it.
- With *Both ways*, nothing loops: what came from WeTrakr is marked as
  already sent, so the daily send never sends it back.

**Show statuses with WeTrakr.** A show's *On hold* and *Dropped* (and picking
it up again) can follow WeTrakr, both off by default and per person: **Get
show statuses** on the Get page (with a preview first, like the rest of that
page) and **Send show statuses** in the send options. Each works in its own
direction, so with *Both ways* and both switched on a status changed on either
side shows up on the other after the next sync. The rules:

- If it changed on both sides since the last sync, the newest change wins.
  A Spool status set before this version has no date, so Spool's stays.
- A status never adds or removes a watch. A show Spool counts as finished is
  never changed by a status, a show WeTrakr has that Spool doesn't is left
  out, and a show whose progress you removed in Spool is not brought back.
- WeTrakr's own watching, waiting and watched all count as "watching" here,
  so a caught-up show isn't sent back and forth.
- WeTrakr calls On hold `hold` when Spool sends it, and still answers
  `paused`. Episodes Spool sends for a show that is On hold or Dropped move it
  to watching on WeTrakr, so Spool sends its status again right after.
- WeTrakr's two status lists are only read when they changed there or Spool
  has a change to send: on a quiet day this adds no request.

**Continue watching with WeTrakr.** Where you left a movie or an episode
halfway can be kept the same in Spool and WeTrakr, off by default: **Get
Continue watching** on the Get page (with a preview first) and **Send Continue
watching** in the send options, each its own direction.

- Spool keeps one position per title (for a show, the episode you are in);
  WeTrakr keeps a whole percent per movie or episode. A position that comes
  back rounded by a percent is the same one, so nothing goes back and forth.
- If a position moved on both sides since they last agreed, the newest wins.
- A position never adds or removes a watch and never changes a status: a
  title that is On hold, Dropped or finished in Spool is left out, and so is
  one Spool doesn't have. A position from before a watch Spool already has of
  that movie or episode isn't brought back, and neither is one you cleared in
  Spool while WeTrakr's stayed the same.
- A title WeTrakr is playing right now is taken once it is paused there.
- Spool reads WeTrakr's playing list only when it changed there, and sends
  every moved position in one request per sync, however often you paused.

**Playing now on WeTrakr.** **Show what I'm playing on WeTrakr** on the
WeTrakr card (off by default, since others may see it there, and only while
the card sends to WeTrakr) passes play, pause and stop on to WeTrakr as they
happen. Spool only knows them from the Nuvio add-on and the scrobble link; an
event those ignore sends nothing.

- One viewing is one watch on both sides. Spool counts a watch at 90% and
  tells WeTrakr to do the same (WeTrakr's own default is 80%). A finished
  stop that WeTrakr logged counts as sent, so the history send skips it, and
  the play WeTrakr logged at its own clock is taken for Spool's watch (within
  6 hours) when it comes back.
- WeTrakr asks for events, not a steady stream: a seek or a repeated start
  sends nothing, a pause goes out only after it has lasted two minutes (a
  short pause sends nothing), and a stop always goes out, in order.
- Start and pause stop 100 requests before Spool's own daily pause point, so
  stops and the sync still go out. A stop the daily limit refuses leaves the
  watch for the normal history send.
- If a player closes without a stop, WeTrakr ends that session by its own
  clock and may count it as watched. That play then comes into Spool once.

**WeTrakr's community rating.** **Show WeTrakr's community rating** on the
WeTrakr card (off by default, in any direction) adds WeTrakr's community score
to the scores on a title's page: the score out of 10 and its votes, named and
linked to WeTrakr as its terms ask. It is the community score
(`ratings.wetrakr`), not the plain `rating`, which averages several sources.

- Only titles someone with the option on opens are fetched, in the
  background, never the whole library. The page never waits: while the first
  fetch runs the score slot asks again for up to 45 seconds, then gives up.
- A score is kept for a day and shared by everyone on the server, so opening
  the page again makes no new request. A title WeTrakr does not have is asked
  for again after a week; a failure (slow, down) after 30 minutes, and an
  older score stays on the page meanwhile.
- These are public reads with the app key only, so they never spend your own
  daily requests. They stop 100 requests before the app's pause point
  (`WETRAKR_APP_QUOTA_PAUSE_AT`), so the syncs keep their room.
- Nothing shows for a title without votes, or when WeTrakr isn't set up on
  the server or you aren't connected. The link goes to wetrakr.com: WeTrakr's
  docs give no address for a title's own page.

**Watches removed on WeTrakr.** Spool never removes a watch by itself, since
it may be your backup. On the WeTrakr card, **Ask about watches removed on
WeTrakr** (off by default) makes a removal on WeTrakr a question instead: the
card says how many watches were removed there, and **Review** lists them with
**Remove here too** or **Keep in Spool** for each (or for all).

- Only a watch that came from WeTrakr or was sent there is asked about, and
  only the exact play that was removed: Spool keeps WeTrakr's id for each
  play. Turning the switch on matches those ids to the watches synced before
  (one read of WeTrakr's history, 5,000 plays a request); a watch it can't
  match exactly is never asked about.
- Keep in Spool is not asked again for that watch, and a kept watch is not
  sent back to WeTrakr by itself.
- It needs *Import into Spool* or *Both ways*, because it reads WeTrakr's
  change journal.

**How Spool keeps WeTrakr requests low.** A routine sync first asks WeTrakr
what changed since the last one (one request). On a day with no new watches
that is all it does. When something changed, it reads WeTrakr's change
journal and applies the new plays straight from it. If a play belongs to a
title Spool doesn't have yet, it falls back to reading that part of the
history the usual way. A first import reads WeTrakr's small "compact" pages
(up to 5,000 plays per request instead of 100). It names each title from
Spool's own library or from TMDB, so naming costs no WeTrakr requests. Only
a play whose title neither can name is read in full, one request each. Spool
also reads the limits WeTrakr sends back with every answer. When the
account's or the app key's requests for the day are nearly used up (50 left
by default, `WETRAKR_QUOTA_HEADROOM`), it pauses WeTrakr until the next day
(UTC), whatever the plan. When the per-minute allowance is nearly used up,
it waits for it to reset. The first sync after updating to this version
still reads the history the usual way, once.

### Nuvio

Nuvio has no public developer API or OAuth flow, so this works differently
from Trakt/Simkl above: there's no server-owner setup step at all — every
profile connects with its own Nuvio email/password directly from Settings
& Import → Connect. If the account has more than one Nuvio profile, you'll
be asked to pick one right after signing in.

Nuvio's password is only ever used for that one sign-in request and is
never stored; only the resulting refresh token is, encrypted at rest
(derived from `DJANGO_SECRET_KEY`, no separate key to manage - no access
token is ever persisted at all, since Nuvio's own backend rotates the
refresh token on every use and a fresh access token is requested at the
start of every sync/scan). Same as Trakt/Simkl above, a daily background
sync keeps history/continue-watching progress up to date, and the first
connection goes through **Import Review** before anything's written -
only watch history is reviewable so far; continue-watching progress
stays routine-sync-only for now, so it starts appearing the day after a
first reviewed import via the normal daily sync, not gated behind it.

After the first sync, Spool reads only what changed in Nuvio since the
last one (Nuvio's own change feeds), so routine syncs stay quick for a
long history. If the changes can't be trusted (an error, or the feed
looks reset), that sync reads everything instead, and a sync that fails
is read again in full detail next time. A watch removed in Nuvio is
never deleted in Spool. Signing in to Nuvio again starts over with one
full read.

#### Sending your history to Nuvio

Settings & Import → Nuvio → **Send my history to Nuvio** → *Review and
send* opens a preview before anything is sent: how many movies and
episodes Spool has that your Nuvio profile doesn't, how many are already
there, and which titles can't be matched (no IMDb or TMDB id). Nothing is
sent until you press the Send button on that page. Sending only adds
watches, with their real watch dates; it never removes or changes
anything already in Nuvio, never sends back a watch that came from Nuvio
in the first place, and never sends the same watch twice (pressing it
again sends only what is still missing). A send that fails shows up in
Settings → Logs and can simply be run again. Note that Nuvio may show
newly sent shows in its own Continue Watching row.

#### Keeping Nuvio up to date (Send from Spool / Both ways)

The Nuvio card's direction setting also offers **Send from Spool** and
**Both ways**, per person and off by default (existing connections keep
"Import into Spool"). After choosing one you get the same preview as
above, and nothing is sent until you confirm it there. From then on, new
watches you log in Spool are added to Nuvio on the card's sync schedule
(or right away with **Send now**), each once and with its own date. Both
ways reads from Nuvio first, so a watch that came from Nuvio is never sent
back, even if you later remove it in Nuvio. It only ever adds: removing a
watch in Spool doesn't remove it in Nuvio. Switching back to importing
only (or off) forgets the confirmation, so turning sending on again asks
for a new review. Only watch history is sent this way.

#### Live watching add-on (optional)

Nuvio 1.2.0 and later can tell an add-on when you start, pause and stop
playing something. The Nuvio card's **Live watching add-on** row makes a
private link for you (**Make a link**); paste it into Nuvio's add-ons once
(per Nuvio profile; Nuvio keeps add-ons per profile). From then on, what
you play shows up on Continue watching right away, and stopping at 90% or
later logs the watch at once instead of at the next sync. The normal sync
keeps working with or without it.

- Treat the link like a password. **Make a new link** turns the old one
  off; **Turn off** removes it. Disconnecting Nuvio, or signing in to
  another Nuvio account or profile, turns it off too. A wrong or old link
  is refused. Spool
  never writes the link to its own logs; if Spool sits behind a reverse
  proxy that logs request paths, those logs will contain it.
- Your Spool must be reachable from the TV or phone running Nuvio, at the
  address shown in the link.
- It only reports what is played from now on (no older history) and only
  ever adds. A watch reported by both the add-on and the sync counts once
  (the same movie or episode within six hours is one watch; it takes
  Nuvio's own time once the sync brings it).
- Events are ignored while the card is set to send only or to
  "Connected, not syncing". Only play events are used; Nuvio's library
  add/remove events aren't asked for.
- **See activity** (on the same row) shows what the add-on received, newest
  first: the time, play, pause or stop, the title and episode, the
  position, what Spool did with it (added to your history, updated
  Continue watching, already there, or ignored and why) and whether it was
  passed on to WeTrakr. Repeated updates of the same episode are one line.
  The page updates itself every few seconds. Spool keeps the last 100
  messages and at most 7 days per person; each person sees only their own,
  and the link, IP addresses and the requests themselves are never saved.
  It stays out of Settings > Logs.

#### Get library

The **Get library** switch on the Nuvio card (per person, off by default,
shown while the card imports from Nuvio) brings the titles saved in your
Nuvio library into Spool on each sync: *Plan to Watch* titles go to your
Watchlist, and *Watching*, *Completed*, *Dropped* and *On Hold* set the
show's status in Spool. Spool's own data wins: a show that already has a
status in Spool keeps it, a title you have already started or watched in
Spool isn't put on the Watchlist, and a title you remove from the
Watchlist in Spool isn't added back by a later sync. A status alone never
creates watch history (a *Completed* show gets no plays; those come from
Nuvio's watch history). For movies only *Plan to Watch* is used, since a
movie's watched state already comes from its watch history. Nothing is
ever removed in Spool, and nothing is sent to Nuvio by this switch.

#### Send Watchlist

A separate **Send Watchlist** switch on the Nuvio card (per person, off by
default) adds the titles on your Spool Watchlist to your Nuvio library as
*Plan to Watch*. Switching it on opens a preview first: how many titles the
library is missing, how many are already there, and which can't be matched.
Nothing is sent until you confirm; after that, titles you add to the
Watchlist are sent on the card's sync schedule. Spool reads the library
first and only sends titles that aren't in it, so items already in your
Nuvio library, and their status, are left exactly as they are. Nothing is
removed, a title is never added twice, and a title you remove from the
library in Nuvio isn't added back. Only the Watchlist is sent; your other
lists stay in Spool. Switching it off stops it and forgets the
confirmation; it never sends anything while the connection is set to
"Connected, not syncing".

**Caveat:** Nuvio's sync API (`api.nuvio.tv`) is undocumented and
reverse-engineered — this integration (`tracker/integrations/nuvio.py`) is
built from a third-party open-source reference implementation
([github.com/ellite/scrob](https://github.com/ellite/scrob)), not official
docs, and unverified against a live account from this environment. It
could change or break without notice; a failed sync shows up in
Settings → Logs with whatever error the API actually returned.

### TMDB

TMDB works differently from Trakt/Simkl/WeTrakr above: there's no separate
app/redirect URI to register at all. If `TMDB_API_KEY` is already set (the
same key the Movies & TV / Anime / Calendar pages already use — see
[Configuration](CONFIGURATION.md)), connecting your TMDB account from
Settings → Connected apps → Connect just works — TMDB's own auth flow takes a
callback URL as a plain request parameter rather than a pre-registered one,
so there's nothing to configure on themoviedb.org beyond the API key you
probably already have.

TMDB has no watched-history data of its own — only favorites and a
watchlist (movies and TV). Connecting syncs both into Spool the same way a
backup's own lists restore: new items are added, nothing already on a list
is touched, and items already in your library are matched by TMDB id
directly (no fuzzy matching needed, since every item already carries one).
A daily background sync keeps both lists up to date afterward; the first
connection reviews what's about to be added before anything's written, the
same **Import Review** page every other source uses.

### MyAnimeList

1. Register an application at
   [myanimelist.net/apiconfig](https://myanimelist.net/apiconfig).
2. Set the app's redirect URI to exactly what Spool will send (see the
   Trakt/Simkl/WeTrakr redirect URI notes above for the reverse-proxy vs.
   direct-host distinction — it's `/import/mal/callback/` here).
3. Put the client ID/secret in `.env` as `MAL_CLIENT_ID` / `MAL_CLIENT_SECRET`
   and restart the web service: `docker compose up -d --force-recreate web`
4. Settings → Connected apps → Connect.

MyAnimeList's anime list carries a status (watching/completed/on
hold/dropped/plan to watch), a score, and a cumulative episodes-watched
count — but not *which* episodes, unlike Trakt/Simkl. Spool fills in the
earliest episodes in season/episode order up to that count, matched against
TMDB; a show that can't be matched to a TMDB series at all is skipped rather
than guessed at. "Plan to watch" goes on the Watchlist instead of becoming
watch history. MAL's access tokens last an hour and refresh tokens a month —
if a connection sits completely idle for longer than that, it'll need
reconnecting.

**Caveat:** same caveat as Nuvio above — MyAnimeList's own API documentation
pages weren't reachable while building this (they returned an error to
direct requests), so the OAuth flow and list-endpoint shape were built
against third-party reference clients rather than the primary source. Do a
small test sync first and spot-check a few titles before trusting a full
import.

### AniList and Kitsu

No server setup at all - both publish a person's anime list by username, so
there is nothing for the server owner to register.

1. Settings → Connected apps (or Import and backups) → type your AniList or Kitsu
   username → Connect. The name is checked first, so a typo or a private list
   is reported straight away. (For Kitsu use the name in your profile address.)
2. Choose what it may do (read, or connected but not syncing). Reading starts
   an **Import Review**: nothing is written until you confirm it.
3. After that Spool re-reads the list on the schedule on the card and adds
   anything new. "Review full import" scans the whole list again.

Your list has to be **public**; a private one is refused with a message
saying so. Both are read through the same code MyAnimeList uses, so the
statuses, scores, "watched N episodes" handling and Plan to watch → Watchlist
rules above all apply. Titles are matched by their MyAnimeList id where AniList
or Kitsu knows it (most do), which is what filler flags and an earlier MyAnimeList
connection key on, and otherwise by name and year.

### Anime list file (XML)

Settings → Import and backups → the **Anime list** tile. Upload the file
MyAnimeList's own **Export my list** makes (`.xml` or `.xml.gz`), or an
AniList/Kitsu list converted to that format. It goes through Import Review like
everything else. MyAnimeList's export doesn't say *when* you watched something:
an entry with a finish or start date uses it, and one with neither is dated the
day of the import.

## Importing a CSV, JSON, or ZIP file

Settings → Import and backups → the **Another tracker** tile. Works with a `.csv`, `.json`, or `.zip` file
(up to 50MB) — Trakt's or Simkl's own CSV export, Trakt's "Export now" zip,
or a generic CSV/JSON. CSV headers are matched case-insensitively with
common aliases (`title`/`name`, `type`/`media_type`, `date`/`watched_date`,
etc.); upload takes you to a preview where you can correct any column the
auto-detection guessed wrong.

Nothing is written to Spool yet at this point — confirming the preview
stages the parsed file as an **Import Review** session instead of
importing directly. The review page shows every row the file contained,
broken down by New/Existing/Duplicate/Error, with filters and search
(server-side, so a 10,000-row export never renders as one giant page) and
selection controls (by content type or by bucket, plus per-row checkboxes)
before anything is committed. Rows that fail to parse or fail validation
(bad date, unknown media type, missing title, a TV/anime row missing its
season/episode) show up under **Error** and are never selected automatically.
A row that would just duplicate a watch you've already logged shows up
under **Duplicate**, also unselected by default — importing it would have
no effect. Only what you leave selected when you click **Import** actually
gets written; **Cancel** discards the staged review data and imports
nothing.

Titles are matched the same way Trakt/Simkl/WeTrakr/Nuvio's own sync
matches them (provider id → TMDB id → fuzzy name/year → reuse across
providers), so importing a title already pulled in via Trakt/Simkl/WeTrakr
sync — or reviewing the same file twice — won't create duplicates.

## Importing from IMDb, Letterboxd, or TV Time

None of the three has a public API Spool can sync against, so these all
work by uploading an export file you download yourself — same Import
Review flow as above (nothing written until you confirm), just with
dedicated tiles in Settings → Import and backups since none of their formats are
the generic CSV shape.

**IMDb** — imdb.com/list/ratings for your ratings export, imdb.com/watchlist
for your watchlist export; each has its own **Export** button. Upload
either CSV on the IMDb tile in **Import and backups** — which one it is gets
detected from its columns automatically, no need to pick.

IMDb's ratings export is the only "watched" signal it has at all — there's
no separate watched-but-not-rated history to import, because IMDb doesn't
track or export one. A rating's own "Date Rated" is used as the watched
date (the closest thing available; it's when you rated it, not necessarily
when you watched it). An individual episode rating is skipped, not guessed
at — the export has no season/episode number to place it correctly.
Watchlist rows go onto your Spool Watchlist, matched by their IMDb id when
available for an accurate TMDB/poster match, name+year otherwise.

**Letterboxd** — Settings → Import & Export → **Export your data**
downloads one zip containing `watched.csv`, `ratings.csv`, `diary.csv` and
`watchlist.csv`. Upload the whole zip under the Letterboxd card. `watched.csv`
(real watch history — every film marked watched, rated or not) is merged
with `ratings.csv` by title+year to attach a rating where one exists
(Letterboxd's 0.5–5★ scale is doubled onto Spool's 1–10); `watchlist.csv`
goes onto your Spool Watchlist. Letterboxd is films-only, so everything
imports as a movie. None of Letterboxd's own export rows carry a stable,
public film id (`Letterboxd URI` is a private per-account short link, not
one), so matching is always by title+year — same fuzzy-match limitation a
generic CSV import already has.

**TV Time** — TV Time itself shut down on 2026-07-15, so this is for
migrating a historical export, not an ongoing sync. TV Time never had its
own data-export feature; the export comes from
[Liberator](https://github.com/Hobo-Ware/tv-time-liberator), a third-party
browser extension (add it, sign into TV Time, click its icon, download the
CSV). Upload that CSV under the TV Time card.

Liberator's export carries real per-episode watch history (exact season
and episode numbers, not a guess) and per-movie/episode ratings, plus
which shows and movies you're still mid-way through — those go onto your
Spool Watchlist, the rest become History. Matched by IMDb id when the
export has one for a row, name+year otherwise — Liberator also exports a
TVDB id, but Spool has nothing to match a TVDB id against, so that column
is unused.

## Exporting for another service

Settings > Import and backups > Export > **For another service** has a card for Trakt, Letterboxd and IMDb. **Export** opens a preview first: "X of Y kinds of data will be exported", with what goes in (with real counts), what is only partly in (and why) and what the format cannot hold (and why). Kinds you have none of are not counted against the format. **Download** then builds the ZIP and logs it in Settings > Logs. The preview and the file come out of the same code, so their counts agree. Everything is per profile. The older exports (Spool CSV, Trakt JSON, full backup) are unchanged.

All three files are written from the layouts described below; **none has been tried on the real service yet** (Letterboxd's and IMDb's exact columns could not be checked against their own pages), so treat a first import as a test.

| | Trakt ZIP | Letterboxd ZIP | IMDb ZIP |
|---|---|---|---|
| Watch history | Yes | Movies only | No |
| Rewatches | Yes | Movies (a Rewatch column) | No |
| Watch dates | Yes | Yes | No (only the date a rating was given) |
| Movie ratings | Yes | Yes (1 to 10 halved to stars) | Yes |
| Show ratings | Yes | No | Yes |
| Season ratings | Yes | No | No |
| Episode ratings | No | No | No |
| Watchlist | Yes | Movies only | Yes |
| Lists | Yes | No | Yes |
| TV and anime series | Yes | No | Ratings and lists only |

- **Trakt ZIP** copies the names and shapes of Trakt's own "Export now" ZIP (checked against a real export): `watched-history-N.json` (250 plays a file, a rewatch is its own entry), `watched-movies-N.json`, `watched-shows.json`, `ratings-movies/shows/seasons/episodes.json`, `lists-watchlist.json`, `lists-lists.json` and `lists-list-<id>-<name>.json`. Ratings files follow Trakt's API shapes (the real export checked had none). Account, social, playback, collection and hidden-item files are left out. A show watched as a whole (no episodes) has nothing to write as a play and is left out. Spool's own Trakt ZIP import reads it back.
- **Letterboxd ZIP** holds `diary.csv` (Title, Year, imdbID, tmdbID, WatchedDate, Rating, Rewatch, Tags) and `watchlist.csv` (Title, Year, imdbID, tmdbID). Films only; an anime film counts as a film. WatchedDate is the day in your profile's time zone. Spool's Letterboxd import now also reads a `diary.csv` in this import layout (the `diary.csv` in Letterboxd's own account export is still ignored: its films are in `watched.csv`) and a `Title` column in the watchlist, so the file round-trips.
- **IMDb ZIP** holds `ratings.csv`, `watchlist.csv` and one CSV per list, in IMDb's own export columns. Only titles with an IMDb ID can go in; the rest are skipped and counted in the preview. Runtime, genres and directors come from what Spool has; IMDb Rating, Num Votes and Release Date are left blank. Spool's IMDb import reads the movie ratings and the watchlist back (it does not take a series rating, as before).
- **Missing IMDb IDs.** The Letterboxd and IMDb files lean on IMDb IDs, and Spool only has one for a title that came from an IMDb or TV Time import. Their previews say how many titles have none and offer **Fill in missing IDs**: a background job asks TMDB for each title's IMDb ID, one request per title and only once (a title TMDB has none for is remembered as checked). It only looks at titles in your own history, ratings, Watchlist and lists, stops if TMDB stops answering, and shows up in Settings > Logs as Fill IMDb IDs. The export works either way: Letterboxd matches rows without an IMDb ID by TMDB ID or title and year, and the IMDb file skips them (the preview counts them).
- **Big libraries.** Over 5,000 plays and list rows, Download hands the build to a background worker instead of making you wait. You get a notification (and a card under Activity on Import and backups) with what was exported and left out, and a Download link that works for 7 days. The file is only available to the profile that asked for it.
- **A show's rating.** Spool keeps a show's rating on its latest rated watch, so a show gets one rating (the latest) and episodes are not rated one by one.

## Posters

Trakt's (and WeTrakr's) API doesn't serve poster images at all, and CSV
exports never do either, so titles created via Trakt/Simkl/WeTrakr sync or
CSV import get a best-effort poster looked up from TMDB at creation time — set
`TMDB_API_KEY` (a free v3 API key from [themoviedb.org](https://www.themoviedb.org/settings/api)) in `.env` and
restart `web`/`worker` for this to take effect. It's matched by title +
year search, so an unusual title or a wrong year in the source data can
occasionally miss; titles with no match just keep the gradient-placeholder
fallback rather than erroring.

If you connected Trakt/Simkl (or ran a CSV import) *before* setting
`TMDB_API_KEY`, those titles were created without a poster and won't
retroactively get one — backfill them once the key's in place:

```bash
docker compose exec web python manage.py backfill_posters
```

This looks up every title that currently has no `poster_url`, so it's
safe to re-run any time (already-illustrated titles are skipped).

## Duplicate titles from multiple sync sources

Trakt/Simkl/Nuvio sync each used to only check their *own* provider id
for an already-tracked title before creating a new one — so a movie or
show already synced through one provider got a second, duplicate Title
(with its own WatchEvent) the first time a *different* provider synced
it too. Symptoms: a title showing "not watched" on Movies & TV/Anime
despite History showing it watched, or the same watch appearing twice in
History at the exact same timestamp. Fixed going forward (all three now
reuse an existing Title matched by TMDB id first), but any duplicates
already created need a one-time cleanup:

```bash
docker compose exec web python manage.py merge_duplicate_titles
```

Dry run by default — prints what it would merge without changing
anything. Add `--commit` to actually merge (moves watch history/progress/
ratings/list entries onto the older of the two Titles, deduping any
exact-duplicate watches in the process, then deletes the duplicate).
