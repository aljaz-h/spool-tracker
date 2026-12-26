"""Recommendation lifecycle - see models.Recommendation for the model
and the reasoning for resolving fulfillment via an explicit call at every
WatchEvent-creation site rather than a signal."""

from django.utils import timezone

from . import notifications
from .models import Notification, Recommendation, WatchEvent


MESSAGE_MAX = 160


def clean_message(raw):
    """The optional note: one line of plain text, at most MESSAGE_MAX."""
    return " ".join(str(raw or "").split())[:MESSAGE_MAX]


def send(from_profile, to_profile, title, is_blind=False, message=""):
    """The 'Recommend to' card's one write action - shared by the real
    title_detail page (send_recommendation) and the not-yet-tracked
    preview page (title_preview_send_recommendation), so both notify the
    recipient identically. No-ops (no row, no notification) when the
    target has already watched it - _recommend_context already reflects
    that state as a disabled "Already watched" button; this is the same
    rule enforced server-side, not just cosmetically hidden. get_or_create
    means a second click while one's still pending doesn't double-notify
    (is_blind isn't part of the lookup, so a second click can't flip an
    already-pending rec's mystery status either way).

    is_blind=True omits the title from both the notification's message
    and its title FK - the whole point of a blind recommendation is that
    it stays a surprise until opened on the Dashboard card itself
    (dashboard_recommendations.html); notifications_panel.html links
    straight to the title page whenever a notification carries a title,
    which would give it away instantly otherwise.

    message: the optional "Add a message" note (clean_message). Sending again
    while one is pending never changes the first one's message, and a
    mystery recommendation's notification leaves it out (it can give the
    title away) - the card shows it once opened.

    Returns "already_watched" when nothing was sent because a recipient who
    shares their activity has watched it (Q14), else "sent"."""
    message = clean_message(message)
    if WatchEvent.objects.filter(profile=to_profile, title=title).exists():
        if not to_profile.share_activity:
            # A recipient who keeps their activity private must look the
            # same to the sender whether or not they have watched it, now
            # and on every later render - so the send is still recorded
            # (already resolved, no notification, never pending on their
            # side) and the sender's "Sent" doesn't depend on watch state.
            if not Recommendation.objects.filter(
                from_profile=from_profile, to_profile=to_profile, title=title
            ).exists():
                Recommendation.objects.create(
                    from_profile=from_profile,
                    to_profile=to_profile,
                    title=title,
                    status=Recommendation.Status.WATCHED,
                    is_blind=is_blind,
                    message=message,
                )
            # Looks like any other send to the sender (no watch state leaks).
            return "sent"
        # Q14: a sharing recipient's watch state is visible anyway, so the
        # sender is told why nothing was delivered instead of seeing "Sent".
        return "already_watched"
    _, created = Recommendation.objects.get_or_create(
        from_profile=from_profile,
        to_profile=to_profile,
        title=title,
        status=Recommendation.Status.PENDING,
        defaults={"is_blind": is_blind, "message": message},
    )
    if not created:
        return "sent"
    if created:
        if is_blind:
            notifications.notify(
                to_profile,
                Notification.Kind.RECOMMENDATION_RECEIVED,
                message=f"{from_profile.display_name} sent you a mystery recommendation \U0001f381",
            )
        else:
            notifications.notify(
                to_profile,
                Notification.Kind.RECOMMENDATION_RECEIVED,
                title=title,
                message=_with_note(f"{from_profile.display_name} recommended: {title.name}", message),
            )
    return "sent"


def _with_note(text, message):
    if not message:
        return text
    full = f"{text} \u201c{message}\u201d"
    return full if len(full) <= 255 else full[:254] + "\u2026\u201d"


def mark_title_watched(profile, title):
    """Resolves every pending Recommendation of this exact title sent TO
    this profile - watching any part of it (a movie, or a single episode
    of a show) fulfills it; "watch this" doesn't require finishing a
    whole series. Notifies each sender - except when this profile keeps its
    activity private (share_activity off): the recommendation is still
    resolved, but the sender isn't told, since "X watched it" is exactly
    the watch state a private profile has chosen not to share. Cheap when
    nothing's pending - one query, no writes."""
    pending = Recommendation.objects.filter(
        to_profile=profile, title=title, status=Recommendation.Status.PENDING
    ).select_related("from_profile")
    for rec in pending:
        rec.status = Recommendation.Status.WATCHED
        rec.save(update_fields=["status"])
        if not profile.share_activity:
            continue
        notifications.notify(
            rec.from_profile,
            Notification.Kind.RECOMMENDATION_WATCHED,
            title=title,
            message=f"{profile.display_name} watched your recommendation: {title.name}",
        )


def reply(rec, reaction="", message=""):
    """to_profile's one-shot acknowledgement back to from_profile - a
    reaction chip and/or a short message, deliberately independent of
    status (see models.Recommendation's own docstring: replying doesn't
    mean watched). No-ops - no write, no notification - if rec already
    has a reply (replied_at set): a reply is a quick take in the moment,
    not an editable thread, the same "one click, no further edits" shape
    views.dismiss_recommendation/reveal_recommendation already use. Also
    no-ops if neither reaction nor message was actually given - the reply
    form disables its own submit button in that case, this is the
    server-side half of the same rule, not just a cosmetic one.

    reaction is validated against ReplyReaction's own values (silently
    dropped if not one of them) rather than trusted from the POST body
    directly - the view passes request.POST.get("reply_reaction", "")
    straight through."""
    message = message.strip()[:160]
    if reaction not in Recommendation.ReplyReaction.values:
        reaction = ""
    if rec.replied_at is not None or not (reaction or message):
        return
    rec.reply_reaction = reaction or None
    rec.reply_message = message
    rec.replied_at = timezone.now()
    rec.save(update_fields=["reply_reaction", "reply_message", "replied_at"])

    if reaction:
        reaction_label = Recommendation.ReplyReaction(reaction).label
        summary = f'{reaction_label} – "{message}"' if message else reaction_label
    else:
        summary = f'"{message}"'
    notifications.notify(
        rec.from_profile,
        Notification.Kind.RECOMMENDATION_REPLIED,
        title=rec.title,
        message=f"{rec.to_profile.display_name} replied {summary} to your recommendation: {rec.title.name}",
    )
