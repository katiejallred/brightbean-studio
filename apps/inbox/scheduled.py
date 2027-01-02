"""Scheduled threaded replies: account-scoped approval, claims and delivery."""

import logging
import re
from bisect import bisect_right
from datetime import UTC, timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.composer.models import PlatformPost
from apps.social_accounts.models import SocialAccount
from providers.exceptions import APIError, OAuthError, RateLimitError, TokenExpiredError

from .models import InboxMessage, InboxReply, ReplyPublishGate, ScheduledReply
from .services import ReplyStateError, _apply_post_send_side_effects, dispatch_comment_reply

logger = logging.getLogger(__name__)
# These adapters can address a comment directly without an inbox-only identifier.
SUPPORTED_PLATFORMS = {"threads", "facebook", "instagram", "instagram_login", "youtube"}
ACTIVE = ("scheduled", "sending", "sent")
COMMENT_TYPES = ("comment", "mention", "review")
STALE_AFTER = timedelta(minutes=15)
THREADS_BUDGET = 15


def supports_scheduling(message):
    platform = message.social_account.platform
    if platform not in SUPPORTED_PLATFORMS or message.message_type not in COMMENT_TYPES:
        return False
    # Do not silently retarget a nested comment to a different native parent.
    # Facebook/Instagram expose only one nested level; their immediate inbox
    # adapters may choose a sibling reply, which is not exact scheduling.
    if platform == "facebook":
        from providers.facebook import FacebookProvider

        return (
            FacebookProvider._comment_reply_target(message.platform_message_id, message.extra)
            == message.platform_message_id
        )
    if platform in ("instagram", "instagram_login"):
        from providers.meta_comments import resolve_comment_reply_target

        target, _ = resolve_comment_reply_target(message.platform_message_id, message.extra)
        return target == message.platform_message_id
    return True


def _validate(account, parent_id, parent_url, body, scheduled_at):
    if account.platform not in SUPPORTED_PLATFORMS:
        raise ValueError(f"Scheduled threaded replies are unsupported for {account.platform}.")
    if (
        not isinstance(parent_id, str)
        or len(parent_id) > 255
        or not re.fullmatch(r"[A-Za-z0-9_:.\-]+", parent_id)
        or parent_id in (".", "..")
    ):
        raise ValueError("A valid native platform parent ID is required (not a URL).")
    if parent_url:
        try:
            URLValidator(schemes=["http", "https"])(parent_url)
        except ValidationError as exc:
            raise ValueError("Parent URL must be a valid HTTP(S) URL.") from exc
        if len(parent_url) > 2000:
            raise ValueError("Parent URL is too long.")
    body = (body or "").strip()
    if not body or len(body) > 10000:
        raise ValueError("Reply body must contain 1–10000 characters.")
    if account.platform == "threads" and len(body) > 500:
        raise ValueError("Threads replies cannot exceed 500 characters.")
    if scheduled_at is None or timezone.is_naive(scheduled_at):
        raise ValueError("scheduled_at must be a timezone-aware ISO 8601 date/time.")
    return body


def _lock_account(account_id):
    return SocialAccount.objects.select_for_update().get(pk=account_id)


def _dedupe(account, parent_id, body, *, exclude=None, inbox_reply_id=None):
    # All queue mutations lock the account first, serializing concurrent
    # identical submissions (including edits). Also check historical inbox sends.
    matches = ScheduledReply.objects.filter(
        social_account=account,
        platform_parent_id=parent_id,
        body=body,
    ).filter(Q(status__in=ACTIVE) | Q(delivery_uncertain=True))
    if exclude:
        matches = matches.exclude(pk=exclude)
    old = InboxReply.objects.filter(
        inbox_message__social_account=account,
        inbox_message__platform_message_id=parent_id,
        body=body,
        status=InboxReply.Status.SENT,
    ).exclude(pk=inbox_reply_id)
    if matches.exists() or old.exists():
        raise ValueError(
            "An identical reply to this parent is already scheduled, sent, or awaiting delivery verification."
        )


def _snapshot(message):
    if not message:
        return {}
    extra = message.extra or {}
    return {
        "parent_author_username": (message.sender_handle or message.sender_name)[:255],
        "parent_text_snapshot": message.body,
        "parent_extra": {
            key: extra[key] for key in ("parent_id", "post_id", "stored_post_id", "reply_edge") if key in extra
        },
    }


@transaction.atomic
def schedule_reply(
    *,
    account,
    parent_id,
    body,
    scheduled_at,
    parent_url="",
    author=None,
    parent_author_username="",
    parent_text_snapshot="",
):
    account = _lock_account(account.pk)
    body = _validate(account, parent_id, parent_url, body, scheduled_at)
    _dedupe(account, parent_id, body)
    message = InboxMessage.objects.filter(social_account=account, platform_message_id=parent_id).first()
    if message and not supports_scheduling(message):
        raise ValueError("This inbox item does not support scheduling to its exact parent ID.")
    snapshot = _snapshot(message)
    if parent_author_username:
        snapshot["parent_author_username"] = parent_author_username[:255]
    if parent_text_snapshot:
        snapshot["parent_text_snapshot"] = parent_text_snapshot[:10000]
    return ScheduledReply.objects.create(
        social_account=account,
        author=author,
        platform_parent_id=parent_id,
        platform_parent_url=parent_url or "",
        body=body,
        scheduled_at=scheduled_at,
        status=ScheduledReply.Status.SCHEDULED,
        **snapshot,
    )


@transaction.atomic
def schedule_reply_draft(reply, *, scheduled_at):
    account = _lock_account(reply.inbox_message.social_account_id)
    # Queue operations use account -> queue -> inbox draft lock order.
    queued = ScheduledReply.objects.select_for_update().filter(inbox_reply=reply).first()
    reply = InboxReply.objects.select_for_update().get(pk=reply.pk)
    message = reply.inbox_message
    if not supports_scheduling(message):
        raise ValueError("This platform or inbox message does not support scheduled threaded replies.")
    if reply.status != InboxReply.Status.DRAFT:
        raise ReplyStateError("Only an unsent draft can be scheduled. Manage scheduled replies in the queue.")
    body = _validate(account, message.platform_message_id, "", reply.body, scheduled_at)
    _dedupe(account, message.platform_message_id, body, exclude=queued.pk if queued else None, inbox_reply_id=reply.pk)
    if queued:
        queued.body = body
        queued.scheduled_at = scheduled_at
        queued.status = ScheduledReply.Status.SCHEDULED
        queued.next_attempt_at = None
        queued.waiting_on_limit = False
        queued.last_error = ""
        queued.save()
    else:
        queued = ScheduledReply.objects.create(
            social_account=account,
            inbox_reply=reply,
            author=reply.author,
            platform_parent_id=message.platform_message_id,
            body=body,
            scheduled_at=scheduled_at,
            status=ScheduledReply.Status.SCHEDULED,
            **_snapshot(message),
        )
    reply.status = InboxReply.Status.SCHEDULED
    reply.save(update_fields=["status", "updated_at"])
    return queued


@transaction.atomic
def update_scheduled_reply(reply, *, body=None, scheduled_at=None, action="edit"):
    account = _lock_account(reply.social_account_id)
    reply = ScheduledReply.objects.select_for_update().get(pk=reply.pk)
    if reply.status in ("sending", "sent") or reply.delivery_uncertain:
        raise ReplyStateError(
            "Delivery has started or is unconfirmed. Verify the public thread before taking any further action."
        )
    if action == "cancel":
        if reply.status != "scheduled":
            raise ReplyStateError("Only a scheduled reply can be cancelled.")
        reply.status = ScheduledReply.Status.DRAFT
        reply.next_attempt_at = None
        reply.waiting_on_limit = False
        reply.last_error = ""
    else:
        if action not in ("edit", "send_now", "retry"):
            raise ValueError("Unknown reply action.")
        if action == "retry" and reply.status != "failed":
            raise ReplyStateError("Only failed replies can be retried.")
        if reply.status not in ("draft", "scheduled", "failed", "cancelled"):
            raise ReplyStateError("Reply cannot be edited.")
        when = timezone.now() if action in ("send_now", "retry") else (scheduled_at or reply.scheduled_at)
        body = _validate(
            account, reply.platform_parent_id, reply.platform_parent_url, reply.body if body is None else body, when
        )
        _dedupe(account, reply.platform_parent_id, body, exclude=reply.pk, inbox_reply_id=reply.inbox_reply_id)
        reply.body = body
        reply.scheduled_at = when
        reply.status = ScheduledReply.Status.SCHEDULED
        # Editing cannot bypass a platform's account-wide cooldown.
        if not reply.waiting_on_limit:
            reply.next_attempt_at = None
            reply.last_error = ""
    if reply.inbox_reply_id:
        draft = InboxReply.objects.select_for_update().get(pk=reply.inbox_reply_id)
        if draft.status not in ("draft", "scheduled"):
            raise ReplyStateError("The original inbox draft has already been sent or changed.")
        draft.status = InboxReply.Status.DRAFT if action == "cancel" else InboxReply.Status.SCHEDULED
        draft.body = reply.body
        draft.save(update_fields=["status", "body", "updated_at"])
    reply.save()
    return reply


def write_times(account, start, end, *, include_queue=True):
    """Known Studio writes. External writes cannot be counted here."""
    posts = PlatformPost.objects.filter(social_account=account)
    replies = ScheduledReply.objects.filter(social_account=account)
    old_replies = (
        InboxReply.objects.filter(inbox_message__social_account=account, status="sent")
        .exclude(scheduled_delivery__status="sent")
        .exclude(platform_reply_id="")
    )
    times = list(posts.filter(published_at__range=(start, end)).values_list("published_at", flat=True))
    times += list(
        posts.filter(first_comment_posted_at__range=(start, end)).values_list("first_comment_posted_at", flat=True)
    )
    times += list(replies.filter(status="sent", sent_at__range=(start, end)).values_list("sent_at", flat=True))
    if include_queue:
        now = timezone.now()
        pending_posts = posts.filter(status="scheduled").annotate(
            effective=Coalesce("scheduled_at", "post__scheduled_at")
        )
        pending_replies = replies.filter(status__in=("scheduled", "sending"))
        if start <= now <= end:
            # An overdue queue is still going to consume today's budget.
            times += [max(t, now) for t in pending_posts.filter(effective__lte=end).values_list("effective", flat=True)]
            times += [
                max(t, now)
                for t in pending_replies.filter(scheduled_at__lte=end).values_list("scheduled_at", flat=True)
            ]
        else:
            times += list(pending_posts.filter(effective__range=(start, end)).values_list("effective", flat=True))
            times += list(
                pending_replies.filter(scheduled_at__range=(start, end)).values_list("scheduled_at", flat=True)
            )
    times += list(old_replies.filter(sent_at__range=(start, end)).values_list("sent_at", flat=True))
    return sorted(times)


def budget_warning(reply):
    if reply.social_account.platform != "threads" or not reply.scheduled_at or reply.status != "scheduled":
        return None
    when = max(timezone.now(), reply.scheduled_at)
    window = timedelta(hours=24)
    times = write_times(reply.social_account, when - window, when + window)
    # Only windows containing the requested time; examine each possible end.
    # Overdue queued writes are counted as due now.
    peak = max(
        (
            bisect_right(times, end) - bisect_right(times, end - window)
            for end in [when, *(t for t in times if when < t < when + window)]
        ),
        default=0,
    )
    if peak > THREADS_BUDGET:
        return f"Estimated {peak} Studio writes in a rolling 24h window (Threads advisory limit ~{THREADS_BUDGET}). Replies may be delayed."
    return None


def serialize(reply):
    def iso(value):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z") if value else None

    gate = ReplyPublishGate.objects.filter(social_account_id=reply.social_account_id).first()
    waiting = reply.status == "scheduled" and (
        reply.waiting_on_limit
        or bool(gate and gate.waiting_on_limit and gate.next_attempt_at and gate.next_attempt_at > timezone.now())
    )
    return {
        "id": str(reply.pk),
        "reply_id": str(reply.pk),
        "inbox_reply_id": str(reply.inbox_reply_id) if reply.inbox_reply_id else None,
        "social_account_id": str(reply.social_account_id),
        "platform": reply.social_account.platform,
        "platform_parent_id": reply.platform_parent_id,
        "platform_parent_url": reply.platform_parent_url,
        "parent_author_username": reply.parent_author_username,
        "parent_text_snapshot": reply.parent_text_snapshot,
        "body": reply.body,
        "status": reply.status,
        "scheduled_at": iso(reply.scheduled_at),
        "next_attempt_at": iso(
            max(filter(None, [reply.next_attempt_at, gate.next_attempt_at if gate else None]), default=None)
        )
        if reply.status == "scheduled"
        else None,
        "attempt_count": reply.attempt_count,
        "last_error": reply.last_error,
        "waiting_on_limit": waiting,
        "delivery_uncertain": reply.delivery_uncertain,
        "sent_at": iso(reply.sent_at),
        "platform_reply_id": reply.platform_reply_id,
        "platform_reply_url": reply.platform_reply_url,
        "budget_warning": budget_warning(reply),
    }


def _spacing():
    return timedelta(seconds=max(30, getattr(settings, "SCHEDULED_REPLY_SPACING_SECONDS", 60)))


@transaction.atomic
def _claim(account_id, now):
    account = _lock_account(account_id)
    gate, _ = ReplyPublishGate.objects.get_or_create(social_account=account)
    if gate.next_attempt_at and gate.next_attempt_at > now:
        return None
    if ScheduledReply.objects.filter(social_account=account, status="sending").exists():
        return None
    reply = (
        ScheduledReply.objects.select_for_update()
        .filter(
            social_account=account,
            status="scheduled",
            scheduled_at__lte=now,
        )
        .filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
        .order_by("scheduled_at", "created_at", "pk")
        .first()
    )
    if not reply:
        return None
    # An immediate inbox send after cancellation must not be sent again.
    try:
        _dedupe(account, reply.platform_parent_id, reply.body, exclude=reply.pk, inbox_reply_id=reply.inbox_reply_id)
    except ValueError as exc:
        reply.status = "failed"
        reply.last_error = str(exc)
        reply.save()
        return None
    reply.status = "sending"
    reply.last_attempt_at = now
    reply.attempt_count += 1
    reply.waiting_on_limit = False
    reply.save()
    gate.next_attempt_at = now + _spacing()
    gate.waiting_on_limit = False
    gate.save()
    return reply


def _retry_at(exc, reply, now):
    retry_after = getattr(exc, "retry_after", None)
    reset = getattr(exc, "resets_at", None)
    if reset and reset > now:
        return max(now + _spacing(), reset)
    if retry_after is not None:
        return now + max(_spacing(), timedelta(seconds=max(0, retry_after)))
    if reply.social_account.platform == "threads":
        known = write_times(reply.social_account, now - timedelta(hours=24), now, include_queue=False)
        if len(known) >= THREADS_BUDGET:
            return max(now + _spacing(), known[-THREADS_BUDGET] + timedelta(hours=24, seconds=60))
    return now + timedelta(minutes=min(360, 15 * 2 ** min(reply.attempt_count - 1, 5)))


def _confirmed_reply(reply):
    if reply.social_account.platform != "threads":
        return None
    from apps.publisher.engine import _resolve_publish_credentials
    from providers import get_provider

    account = reply.social_account
    try:
        provider = get_provider(account.platform, _resolve_publish_credentials(account))
        return provider.find_own_reply(
            account.oauth_access_token, reply.platform_parent_id, reply.body, account.account_platform_id
        )
    except Exception:
        logger.warning("Could not reconcile scheduled reply %s", reply.pk)
        return None


@transaction.atomic
def _finish(reply, *, result=None, error=None, uncertain=False, rate_limited=False):
    account = _lock_account(reply.social_account_id)
    row = ScheduledReply.objects.select_for_update().get(pk=reply.pk)
    if row.status != "sending" or row.attempt_count != reply.attempt_count:
        return
    now = timezone.now()
    gate, _ = ReplyPublishGate.objects.get_or_create(social_account=account)
    gate.next_attempt_at = now + _spacing()
    gate.waiting_on_limit = False
    if result:
        row.status = "sent"
        row.sent_at = now
        row.platform_reply_id = result["id"]
        url = result.get("permalink", "")
        try:
            if url:
                URLValidator(schemes=["http", "https"])(url)
            row.platform_reply_url = url[:2000]
        except (ValidationError, TypeError):
            row.platform_reply_url = ""
        row.last_error = ""
    elif rate_limited:
        row.status = "scheduled"
        row.next_attempt_at = _retry_at(error, row, now)
        row.waiting_on_limit = True
        gate.next_attempt_at = row.next_attempt_at
        gate.waiting_on_limit = True
        row.last_error = str(error)
    else:
        row.status = "failed"
        row.delivery_uncertain = uncertain
        row.last_error = str(error)
        if uncertain:
            row.last_error += " Delivery could not be confirmed. Check the public thread; automatic retry is disabled."
    gate.save()
    row.save()
    if row.status == "sent":
        if row.inbox_reply_id:
            InboxReply.objects.filter(pk=row.inbox_reply_id, status="scheduled").update(
                status="sent", platform_reply_id=row.platform_reply_id, sent_at=now, updated_at=now, send_error=""
            )
        message = InboxMessage.objects.filter(
            social_account=account, platform_message_id=row.platform_parent_id
        ).first()
        if message:
            transaction.on_commit(lambda: _safe_side_effects(message, now))


def _safe_side_effects(message, now):
    try:
        _apply_post_send_side_effects(message, sent_at=now)
    except Exception:
        logger.exception("Scheduled reply sent; inbox status update failed for %s", message.pk)


def _deliver(reply):
    try:
        result = dispatch_comment_reply(
            reply.social_account, reply.platform_parent_id, reply.body, extra=reply.parent_extra
        )
        if not result.platform_message_id:
            raise RuntimeError("Platform returned no reply ID.")
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        # Meta also returns some rate limits as 400/403 Graph API errors.
        meta_error = (getattr(exc, "raw_response", {}) or {}).get("error", {})
        threads_limited = (
            reply.social_account.platform == "threads"
            and status in (400, 403)
            and isinstance(meta_error, dict)
            and (
                str(meta_error.get("code")) in {"4", "17", "32", "613"}
                or "rate limit" in str(meta_error.get("message", "")).lower()
            )
        )
        if isinstance(exc, RateLimitError) or status == 429 or threads_limited:
            _finish(reply, error=exc, rate_limited=True)
        elif isinstance(exc, (NotImplementedError, OAuthError, TokenExpiredError)) or (
            isinstance(exc, APIError) and status is not None and 400 <= status < 500 and status != 408
        ):
            _finish(reply, error=exc)
        else:
            confirmed = _confirmed_reply(reply)
            _finish(reply, result=confirmed, error=exc, uncertain=not confirmed)
    else:
        permalink = result.extra.get("permalink", "")
        # Commit the confirmed ID before any optional read or other side effect.
        _finish(reply, result={"id": result.platform_message_id, "permalink": permalink})
        if not permalink and reply.social_account.platform == "threads":
            try:
                from apps.publisher.engine import _resolve_publish_credentials
                from providers import get_provider

                account = reply.social_account
                provider = get_provider(account.platform, _resolve_publish_credentials(account))
                permalink = provider.get_reply_permalink(account.oauth_access_token, result.platform_message_id)
                if permalink:
                    URLValidator(schemes=["http", "https"])(permalink)
                    ScheduledReply.objects.filter(
                        pk=reply.pk, status="sent", platform_reply_id=result.platform_message_id
                    ).update(platform_reply_url=permalink[:2000])
            except Exception:
                logger.debug("Reply permalink unavailable for %s", reply.pk)


def poll_scheduled_replies():
    """One reply per eligible account per poll; no network call inside a claim."""
    now = timezone.now()
    stale = ScheduledReply.objects.filter(status="sending", last_attempt_at__lt=now - STALE_AFTER)
    for reply in stale.select_related("social_account")[:100]:
        confirmed = _confirmed_reply(reply)
        _finish(
            reply, result=confirmed, error=RuntimeError("Publisher stopped during delivery."), uncertain=not confirmed
        )
    due = (
        ScheduledReply.objects.filter(status="scheduled", scheduled_at__lte=now)
        .filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
        .exclude(social_account__replypublishgate__next_attempt_at__gt=now)
    )
    account_ids = list(due.order_by("social_account_id").values_list("social_account_id", flat=True).distinct()[:100])
    for account_id in account_ids:
        try:
            reply = _claim(account_id, now)
            if reply:
                _deliver(reply)
        except Exception:
            logger.exception("Scheduled reply publisher failed for account %s", account_id)
