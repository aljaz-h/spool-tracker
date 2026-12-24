"""Corrects every show's Watching row that points at the wrong next episode.

Before 0.207.1 the next episode was the next *local* Episode row, and the
local table is sparse, so a show watched up to S4E15 with only an S7E1 row
stored pointed at S7E1. This works the right one out again
(completion.resolve_current_episode) and changes only
WatchProgress.current_episode (plus the player position that belonged to the
old episode). It never creates, changes or deletes a play, never touches a
dropped or finished show, and keeps a player's real in-progress episode.
Running it again after --apply changes nothing.

    python manage.py fix_next_episodes          # only list what would change
    python manage.py fix_next_episodes --apply  # change it
"""

from django.core.management.base import BaseCommand

from tracker import completion
from tracker.models import MediaType, WatchProgress


def _label(key):
    return f"S{key[0]}E{key[1]}" if key else "nothing"


def _why(old, new, anchor, done, ever, fillers=()):
    """Why the stored episode was wrong, in a few words."""
    rewatch = done != ever
    if old is None:
        return "no episode was stored"
    if old[0] == 0:
        return "stored a special"
    if new in ever:
        return "rewatch: everything aired is watched, so the rewatch goes on"
    if old == anchor:
        why = "stored the episode watched last, not the next one"
    elif old in ever:
        why = "stored episode was already watched"
    elif old <= anchor:
        why = "stored episode is before the last one watched"
    else:
        why = "stored episode skipped unwatched aired episodes (no local rows in between)"
    skipped = [k for k in fillers if anchor < k < new and k not in ever]
    if skipped:
        why += f"; skips {len(skipped)} filler episode{'s' if len(skipped) != 1 else ''}"
    if rewatch:
        why += "; rewatch, but an unwatched aired episode comes first"
    return why


class Command(BaseCommand):
    help = "List (or with --apply correct) every Watching show's next episode. No play is touched."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the corrections. Without it nothing is changed.")

    def handle(self, *args, apply=False, **options):
        rows = (
            WatchProgress.objects.filter(status=WatchProgress.Status.WATCHING)
            .exclude(title__media_type=MediaType.MOVIE)
            .select_related("profile", "title", "current_episode")
            .order_by("profile__display_name", "title__name", "pk")
        )
        fixed = 0
        for progress in rows.iterator():
            title = progress.title
            details = None
            if title.media_type == MediaType.ANIME and title.external_ids.get("tmdb"):
                from tracker.integrations import tmdb

                details = tmdb.get_tv_details(title.external_ids["tmdb"])
            plays = completion.episode_plays(progress.profile, title)
            fillers = completion.filler_episode_keys(title, details) if details else set()
            episode, changed = completion.resolve_current_episode(
                progress.profile, title, progress, plays, details=details, filler_keys=fillers
            )
            if not changed or episode is None:
                continue
            anchor, done = completion.watch_anchor(plays)
            ever = {(p[0], p[1]) for p in plays if p[0]}
            if fillers:
                # Only filler that TMDB really lists between the two counts in
                # the reason (some shows number later seasons on from the first).
                from tracker.integrations import tmdb

                real = {
                    (number, ep.get("episode_number"))
                    for number in range(anchor[0], episode.season + 1)
                    for ep in (tmdb.get_season_details(title.external_ids["tmdb"], number) or {}).get("episodes") or []
                }
                fillers = fillers & real
            last_at = max(p[2] for p in plays if (p[0], p[1]) == anchor)
            before = progress.current_episode
            old = (before.season, before.episode) if before else None
            new = (episode.season, episode.episode)
            self.stdout.write(
                f"{progress.profile.display_name} | {title.name} | last watched {_label(anchor)} on {last_at:%Y-%m-%d}"
                f" | {_label(old)} -> {_label(new)} | {_why(old, new, anchor, done, ever, fillers)}"
            )
            if apply:
                # A player's position belonged to the old episode.
                WatchProgress.objects.filter(pk=progress.pk).update(
                    current_episode=episode, position_seconds=0, duration_seconds=None
                )
            fixed += 1
        plural = "s" if fixed != 1 else ""
        if apply:
            self.stdout.write(self.style.SUCCESS(f"{fixed} row{plural} corrected."))
        else:
            self.stdout.write(self.style.SUCCESS(
                f"{fixed} row{plural} would be corrected. Nothing was changed; run with --apply to write."
            ))
