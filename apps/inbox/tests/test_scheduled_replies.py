"""Threaded scheduling is durable, scoped and conservative about delivery."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.inbox import scheduled
from apps.inbox.models import ReplyPublishGate, ScheduledReply
from apps.inbox.services import create_reply_draft, send_reply_now
from providers.exceptions import APIError, RateLimitError
from providers.types import ReplyResult

pytestmark = pytest.mark.django_db


@pytest.fixture
def threads(inbox_account):
    inbox_account.platform = "threads"
    inbox_account.save(update_fields=["platform"])
    return inbox_account


def queue(account, parent="123", body="Thanks!", when=None):
    return scheduled.schedule_reply(
        account=account, parent_id=parent, body=body, scheduled_at=when or timezone.now() - timedelta(seconds=1)
    )


def test_direct_schedule_edit_cancel(threads):
    reply = queue(threads)
    assert reply.inbox_reply_id is None
    assert reply.status == "scheduled"
    reply = scheduled.update_scheduled_reply(reply, body="Edited", scheduled_at=timezone.now() + timedelta(days=1))
    assert reply.body == "Edited" and reply.status == "scheduled"
    assert scheduled.update_scheduled_reply(reply, action="cancel").status == "draft"


def test_schedule_existing_draft_and_cancel(inbox_message):
    draft = create_reply_draft(message=inbox_message, body="Answer")
    reply = scheduled.schedule_reply_draft(draft, scheduled_at=timezone.now())
    draft.refresh_from_db()
    assert draft.status == "scheduled"
    with pytest.raises(ValueError), patch("apps.inbox.services._dispatch_to_platform") as send:
        send_reply_now(draft)
    send.assert_not_called()
    scheduled.update_scheduled_reply(reply, action="cancel")
    draft.refresh_from_db()
    assert draft.status == "draft"


def test_duplicate_prevention(threads):
    first = queue(threads)
    with pytest.raises(ValueError, match="identical"):
        queue(threads)
    with patch(
        "apps.inbox.scheduled.dispatch_comment_reply",
        return_value=ReplyResult("r1", {"permalink": "https://threads.net/r1"}),
    ):
        scheduled.poll_scheduled_replies()
    first.refresh_from_db()
    assert first.status == "sent"
    with pytest.raises(ValueError, match="identical"):
        queue(threads)


def test_due_reply_and_spacing(threads):
    first, second = queue(threads), queue(threads, parent="124")
    with patch(
        "apps.inbox.scheduled.dispatch_comment_reply",
        return_value=ReplyResult("r1", {"permalink": "https://threads.net/r1"}),
    ) as send:
        scheduled.poll_scheduled_replies()
        scheduled.poll_scheduled_replies()
    send.assert_called_once()
    assert send.call_args.args[1:] == ("123", "Thanks!")
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.status == "sent" and first.platform_reply_id == "r1"
    assert second.status == "scheduled"


def test_rate_limit_waits_and_drains(threads):
    reply = queue(threads)
    second = queue(threads, parent="456")
    with patch(
        "apps.inbox.scheduled.dispatch_comment_reply", side_effect=RateLimitError("429", retry_after=3600)
    ) as send:
        scheduled.poll_scheduled_replies()
        scheduled.poll_scheduled_replies()
    send.assert_called_once()
    reply.refresh_from_db()
    assert reply.status == "scheduled" and reply.waiting_on_limit and reply.last_error == "429"
    assert scheduled.serialize(second)["waiting_on_limit"]
    assert reply.next_attempt_at > timezone.now() + timedelta(minutes=50)
    ScheduledReply.objects.filter(pk=reply.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
    ReplyPublishGate.objects.filter(social_account=threads).update(
        next_attempt_at=timezone.now() - timedelta(seconds=1)
    )
    with patch(
        "apps.inbox.scheduled.dispatch_comment_reply",
        return_value=ReplyResult("r2", {"permalink": "https://threads.net/r2"}),
    ) as send:
        scheduled.poll_scheduled_replies()
        scheduled.poll_scheduled_replies()
    send.assert_called_once()
    reply.refresh_from_db()
    assert reply.status == "sent" and reply.attempt_count == 2


def test_permanent_failure_and_retry(threads):
    reply = queue(threads)
    with patch("apps.inbox.scheduled.dispatch_comment_reply", side_effect=APIError("parent deleted", status_code=404)):
        scheduled.poll_scheduled_replies()
    reply.refresh_from_db()
    assert reply.status == "failed" and reply.last_error == "parent deleted"
    assert scheduled.update_scheduled_reply(reply, action="retry").status == "scheduled"


def test_ambiguous_delivery_never_retries_blindly(threads):
    reply = queue(threads)
    with (
        patch("apps.inbox.scheduled.dispatch_comment_reply", side_effect=TimeoutError("timeout")) as send,
        patch("apps.inbox.scheduled._confirmed_reply", return_value=None) as confirm,
    ):
        scheduled.poll_scheduled_replies()
        scheduled.poll_scheduled_replies()
    send.assert_called_once()
    confirm.assert_called_once()
    reply.refresh_from_db()
    assert reply.status == "failed" and reply.delivery_uncertain
    with pytest.raises(ValueError, match="unconfirmed"):
        scheduled.update_scheduled_reply(reply, action="retry")
    with pytest.raises(ValueError, match="identical"):
        queue(threads)


def test_reconciles_ambiguous_delivery(threads):
    reply = queue(threads)
    with (
        patch("apps.inbox.scheduled.dispatch_comment_reply", side_effect=TimeoutError),
        patch(
            "apps.inbox.scheduled._confirmed_reply",
            return_value={"id": "confirmed", "permalink": "https://threads.net/x"},
        ),
    ):
        scheduled.poll_scheduled_replies()
    reply.refresh_from_db()
    assert reply.status == "sent" and reply.platform_reply_id == "confirmed"


def test_claim_blocks_competing_worker_and_edits(threads):
    reply = queue(threads)
    claimed = scheduled._claim(threads.pk, timezone.now())
    assert claimed.pk == reply.pk
    assert scheduled._claim(threads.pk, timezone.now()) is None
    with pytest.raises(ValueError, match="started"):
        scheduled.update_scheduled_reply(reply, body="No")


def test_budget_warning(threads):
    when = timezone.now() + timedelta(hours=2)
    for i in range(16):
        reply = queue(threads, parent=str(i), when=when)
    assert "16" in scheduled.budget_warning(reply)


def test_unsupported_platform(inbox_account):
    inbox_account.platform = "pinterest"
    inbox_account.save(update_fields=["platform"])
    with pytest.raises(ValueError, match="unsupported"):
        queue(inbox_account)


@pytest.mark.django_db(transaction=True)
def test_concurrent_claims_only_one_worker(threads):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections

    reply = queue(threads)

    def claim():
        close_old_connections()
        try:
            row = scheduled._claim(threads.pk, timezone.now())
            return row.pk if row else None
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = list(pool.map(lambda _: claim(), range(2)))
    assert claimed.count(reply.pk) == 1
    assert claimed.count(None) == 1


def test_future_reply_not_published_early(threads):
    reply = queue(threads, when=timezone.now() + timedelta(days=1))
    with patch("apps.inbox.scheduled.dispatch_comment_reply") as dispatch:
        scheduled.poll_scheduled_replies()
    dispatch.assert_not_called()
    reply.refresh_from_db()
    assert reply.status == "scheduled"


def test_queue_view_and_edit_cancel(client, threads, org_owner, user):
    from apps.members.models import WorkspaceMembership

    workspace = threads.workspace
    WorkspaceMembership.objects.create(user=user, workspace=workspace, workspace_role="owner")
    client.force_login(user)
    base = f"/workspace/{workspace.id}/inbox/scheduled-replies/"
    when = (timezone.now() + timedelta(days=1)).astimezone().replace(tzinfo=None).isoformat(timespec="minutes")
    response = client.post(
        base + "create/",
        {
            "social_account_id": str(threads.pk),
            "platform_parent_id": "12345",
            "body": "Queued answer",
            "scheduled_at": when,
        },
        follow=True,
    )
    assert response.status_code == 200
    assert b"Queued answer" in response.content
    reply = ScheduledReply.objects.get()
    response = client.post(
        base + str(reply.pk) + "/",
        {
            "action": "edit",
            "scheduled_at": when,
            "body": "Updated answer",
        },
        follow=True,
    )
    assert b"Updated answer" in response.content
    response = client.post(base + str(reply.pk) + "/", {"action": "cancel"}, follow=True)
    assert response.status_code == 200
    reply.refresh_from_db()
    assert reply.status == "draft"


def test_graph_rate_limit_error_stays_scheduled(threads):
    reply = queue(threads)
    error = APIError("Application request limit reached", status_code=400, raw_response={"error": {"code": 4}})
    with patch("apps.inbox.scheduled.dispatch_comment_reply", side_effect=error):
        scheduled.poll_scheduled_replies()
    reply.refresh_from_db()
    assert reply.status == "scheduled" and reply.waiting_on_limit


def test_five_replies_through_publisher_loop(threads):
    from apps.publisher.engine import PublishEngine

    now = timezone.now()
    replies = [queue(threads, parent=str(100 + i), body=f"Answer {i}", when=now) for i in range(5)]
    scheduled.update_scheduled_reply(replies[1], body="Edited answer", scheduled_at=now)
    scheduled.update_scheduled_reply(replies[2], action="cancel")
    with patch(
        "apps.inbox.scheduled.dispatch_comment_reply",
        side_effect=[ReplyResult(str(i), {"permalink": f"https://threads.net/reply/{i}"}) for i in range(4)],
    ) as send:
        for _ in range(4):
            PublishEngine().poll_and_publish()
            # Advance only the account cooldown; no real platform or waiting.
            ReplyPublishGate.objects.filter(social_account=threads).update(next_attempt_at=timezone.now())
    targets = [(call.args[1], call.args[2]) for call in send.call_args_list]
    assert targets == [("100", "Answer 0"), ("101", "Edited answer"), ("103", "Answer 3"), ("104", "Answer 4")]
    assert ScheduledReply.objects.filter(status="sent").count() == 4
    assert ScheduledReply.objects.get(pk=replies[2].pk).status == "draft"
