# Design System: Spool

Spool is a self-hosted household watch tracker for movies, TV and anime. It is
a Django + HTMX + Alpine.js server-rendered app (Tailwind 4 + daisyUI). Every
value below is the shipping theme in `static/src/app.css`, and the component
classes named here are defined there too. Reuse them rather than re-spelling
utility strings in templates. `/ui-kit/` shows every shared part with this
profile's own data; check a page against it.

## 1. Direction

Dark, neutral and media-first. Artwork carries the colour; the interface
around it is grey. Spool is a tracker first and a browser second, so watch
state, progress, ratings and history stay easy to scan.

- **Content sits on tiles.** A section is a `.panel` tile (surface colour,
  24px radius, no border) on the page colour, or plain content on the page.
  No cards inside cards.
- **Neutral greys only.** No tinted backgrounds, no coloured left borders,
  no gradients except the fade over hero artwork.
- **Hero only where there is artwork:** dashboard, discover, show, movie,
  episode and person pages, plus the artwork behind sign in and 404. They
  set `{% block body_attrs %}data-hero{% endblock %}`, which turns the
  header transparent over the art. Every other page uses the plain page
  colour and a solid header.
- **Motion is opt-in** (Settings → Preferences → Appearance, "Interface animations", off by default) and
  `prefers-reduced-motion` always wins. When on: 150-250ms, opacity and
  small translate or scale only.

## 2. Colour

Tokens live in the `spool` daisyUI theme and the `@theme` block in
`app.css`. Never hard-code hexes in templates.

| Token | Value | Use |
|---|---|---|
| `page` / `base-100` | `#111112` | Page background |
| `surface` / `base-200` | `#1b1b1d` | Tiles, cards, menus |
| `raised` / `base-300` | `#28282b` | Buttons, inputs, hover |
| `track` / `line-strong` | `#3a3a3e` | Progress tracks, selected rows, borders |
| `line` | `#2c2c2f` | The one hairline |
| `ink` / `base-content` | `#f1f1f2` | Text |
| `ink-dim` | `#a0a1a6` | Metadata, secondary text |
| `ink-faint` | `#8d8e94` | Placeholders, other-month days (AA on surface) |
| `amber` / `primary` | `#e8a63c` on `#1d1303` | Next up, the main action, focus, today |
| `amber-soft` | `#33291a` | Selected chips, filled rating boxes, New season |
| `watched` / `success` | `#6fbf8b` | Watched, completed |
| `watching` / `info` | `#8ec5f2` | Watching |
| `danger` / `error` | `#ef8b80` | Remove, errors |

Show statuses (TV and anime only; movies are watched or not): Not started
(raised, dim), Watching (light blue), Completed (green), New season
(amber). Use `{% ui_show_status %}`.

Media types have no colour of their own. Where a chart must tell them
apart: amber `movie` `#e8a63c`, `tv` `#8f929b`, `anime` `#5a5d65`, always
with a text label.

## 3. Typography

- **Figtree** (variable, 300-900, self-hosted) for the whole interface,
  headings at 700. Page title 2.25rem, section title 1.5rem, tile title
  1.1875rem, card title 1rem/600, body 1rem, metadata `ink-dim`.
- **Bebas Neue** (`.font-brand`) only for the SPOOL wordmark.
- **JetBrains Mono** only for technical values (API keys, tokens). Episode
  codes and figures use Figtree with `tabular-nums`.
- Metadata joins with commas: "Anime, 2023", "S2E6, 52 min" (`.meta`).
  No middle dots.
- Sentence case everywhere. No letter-spaced uppercase labels.

## 4. Shape and depth

Tiles 24px (`rounded-3xl`, `.panel`), cards and menus 16-20px, posters
11px (`rounded-lg`). Buttons, inputs, chips, segmented controls and the
navbar are full pills. Shadows only on floating things (menus, popovers,
modals).

## 5. Shell

- **Header** (`topbar.html`, `.app-header`): 88px from lg, 64px below.
  The SPOOL wordmark on the left; a centred pill (`.nav-pill`) with Home,
  Discover (menu: Movies, TV shows, Anime with a count each), Calendar,
  Lists and Activity (menu: History, Stats, Household); on the right
  search, notifications, household and the account menu. Menus close on
  Escape (focus returns to their button) and on an outside click. No
  divider lines in the bar, no icons in boxes in menus.
- **Below lg:** the bottom nav (Home, Browse, Search, Alerts, You) and the
  You sheet; the header keeps the wordmark and household button.
- **Footer** (`.app-footer`): version and household size, then the data
  credits (TMDB, Tenrai, TVmaze, AniFiller; TMDB's terms require it).
- **Grid:** `.page` owns the gutters (16 / 24 / 40px) and caps content at
  1920px. Never add side padding inside a page.
- **Fonts and icons are self-hosted:** `static/fonts` (licences next to
  the files) and `static/icons` (Phosphor regular, `LICENSES/`). Icons keep
  the app's old file names as the API (`{% icon "settings" %}`); the `.ph`
  class adds a stroke on the 256 viewBox (round joins): 4.2 for normal
  icons, 3.7 in the navbar (`.ico-nav`, 21px), 3.9 in dropdown menus
  (`.ico-menu`, 20px), 5.5 for small arrows and ticks inside pills, buttons
  and badges (`.ico-sm`). Filled icons (`*-fill`) and brand logos get none.

## 6. Components

All in `app.css` and shown on `/ui-kit/`. Tags are in
`templatetags/ui.py`, partials in `templates/tracker/ui/`.

- **Buttons:** `.btn-primary` (amber, one per screen), `.btn-soft`
  (raised), `.btn-ghost`, `.btn-danger` (coral text). Icon buttons:
  `.icon-ring` (outlined circle) and `.icon-plain`.
- **Poster card** (`partials/poster_card.html`, `discover_tile.html`):
  poster, title, one meta line; the state badge (`.card-state`) top right:
  blue play for watching, green check for watched, amber for new season.
  Actions appear on hover, focus or first tap.
- **Continue card** (`ui/continue_card.html`): 16:9 backdrop with an amber
  progress line, title and episode under it, a mark-watched ring.
- **Show status** (`ui_show_status`), **tracking tiles**
  (`ui_track_tiles`), **rating boxes 1-10** (`ui_rate_boxes`),
  **external scores** (`ui_ext_scores`, only real scores).
- **Episode row** (`ui/episode_row.html`): still, number and name, date,
  runtime, who watched it, and one action: green check (watched), amber
  (up next, on a raised row), clock (not out yet).
- **Schedule guide** (`ui/schedule_guide.html`, data from
  `planner.household_guide`): one row per member with their real free
  window ("Free 19:30 to 23:00"); amber blocks are watched together.
  Never guess where someone is.
- **Search** (`ui_search`, `ui/search_results.html`), **pill select**
  (`ui/pill_select.html`), **menus** (`.menu-surface`, `.menu-row`,
  `.menu-row-key` for W, R, L, `.menu-sep`, `.menu-row-danger`).
- **Tabs and filters:** `.tabs-line` (amber underline), `.seg` pills,
  `.fchip` / `.filter-chip`, `.pager` (amber current page), the dual range
  slider (amber fill, white thumbs).
- **Month calendar** (`ui/month_calendar.html`, `selectors.month_grid`):
  today an amber disc, the picked day an amber ring, up to three dots.
- **Fields:** raised pills with an amber focus ring; an error turns the
  ring coral and the message replaces the help text.
- **Messages:** `ui_toast` (optional icon and an amber action, e.g. Undo),
  `ui_banner`, `ui_empty_state`, `ui_skeleton`.
- **Loading:** a skeleton the shape of the real thing, never a spinner.
  Its sweep is the one looping animation and stops under reduced motion.

## 7. Anti-patterns

- No light theme. No colour per media type outside charts.
- No tinted backgrounds, no coloured left borders, no gradients except
  the hero fade, no glow or glass except the frosted navbar pill and
  phone bar.
- No cards inside cards. No hairline between every row.
- No invented data: titles, people, numbers and artwork come from the
  app; a missing poster shows the plain raised colour.
- No idle animation. Plain, specific copy.

## 8. Settings

Every Settings page is built from nine shared pieces (`app.css`, the `.s-*`
classes; templates under `tracker/templates/tracker/settings/` and `partials/`).
These rules hold on every section.
Small grey text is `ink-dim` (`#a0a1a6`) or lighter, labels are sentence case, and amber is
only for the one primary action and for things that are switched on.

1. **Page frame.** `settings.html` is one page with 12 sections in three
   groups: Personal (Account and security, Preferences, Notifications, My
   schedule, Wrapped), Data (Connected apps, Import and backups, API and
   sharing) and Server, for owners only (Profiles, Integrations, Maintenance,
   Logs). Logs has three tabs: Jobs and syncs, Profile changes, Slow queries.
   On a desktop the section nav is a 262px sticky column on the left
   (`.set-layout`, `.set-side`) and the section fills the rest. There is one
   content width, no narrow or wide variant. On a phone the nav folds into a
   menu above the section. Each section starts with `settings_page_head.html`
   (a title and a one-line description, no icon tile), then its panels
   (`.set-stack`). Old `?tab=` keys of folded sections (security, danger,
   backups, activity_log, query_performance) redirect to their new place
   (`views.SETTINGS_TAB_ALIASES`).
2. **Setting rows.** `settings_card` + `settings_row`: label and one-line help
   on the left, the control on the right, one panel per section, hairline
   dividers, at least 64px tall.
3. **Form fields.** `.s-label` above a 44px `.s-field` with `.s-help` under it; an
   error (`.s-error`) replaces the help text and turns the border red.
4. **Buttons.** One amber primary (`.s-btn-primary`) per page; everything else is
   secondary (`.s-btn`), ghost (`.s-btn-ghost`) or danger (`.s-btn-danger`, outlined
   red). 44px by default; 36px (`.s-btn-compact`) only inside dense tables on a
   desktop. Inside `[data-settings]` daisyUI's `.btn` is held to 44px too.
5. **Status badges.** `status_badge.html`: a dot and a short word - Connected, On,
   Off, Not connected, Not set up, Needs attention (coral, never amber), Failed,
   Coming soon. The same wording everywhere.
6. **Saving.** Toggles, selects and chips save as they change and show "Saved"
   (`settings-save.js`); forms with several text fields use the "You have unsaved
   changes" bar (`.s-unsaved`, Discard / Save changes); one-off actions show their
   result next to the button.
7. **Choosing.** A toggle (`s_toggle.html`) for on and off; a checkbox only inside
   a matrix or list of options (checked is amber); chips (`.s-chip`) for picking
   several - the selected chip is raised and checked, not amber.
8. **File upload.** `file_dropzone.html` + `file-dropzone.js`: a dashed drop area,
   a Choose file button, the chosen file's name and size with a remove button. No
   native "Choose file / No file chosen" input anywhere.
9. **Wording and links.** Sentence case for every title, label and button, the
   sidebar included. Links are underlined light grey (`.s-link`), never amber.

