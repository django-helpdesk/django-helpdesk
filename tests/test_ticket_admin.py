from datetime import timedelta
from http import HTTPStatus

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from helpdesk.models import Queue, Ticket
from helpdesk.views.staff import with_closed_at


class TicketAdminStatusTests(TestCase):
    """
    see https://github.com/django-helpdesk/django-helpdesk/pull/1567
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser(
            "root", "root@example.com", "password"
        )
        cls.queue = Queue.objects.create(title="Accounts", slug="accounts")

    def setUp(self):
        self.client.force_login(self.user)
        self.ticket = Ticket.objects.create(
            title="Ticket",
            queue=self.queue,
            submitter_email="submitter@example.com",
            status=Ticket.REOPENED_STATUS,
        )

    def _save(self, url, **changes):
        form = self.client.get(url).context["adminform"].form
        data = {}
        for bound_field in form:
            value = bound_field.value()
            widget = bound_field.field.widget
            if hasattr(widget, "decompress"):
                for index, part in enumerate(widget.decompress(value)):
                    data[f"{bound_field.html_name}_{index}"] = part or ""
            elif value not in (None, False):
                data[bound_field.html_name] = value
        response = self.client.post(url, data | changes)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

    def _change(self, **changes):
        self._save(
            reverse("admin:helpdesk_ticket_change", args=[self.ticket.pk]), **changes
        )
        self.ticket.refresh_from_db()

    def test_status_change_is_recorded_as_a_private_followup(self):
        self._change(status=Ticket.CLOSED_STATUS)

        self.assertEqual(self.ticket.status, Ticket.CLOSED_STATUS)
        followup = self.ticket.followup_set.get()
        self.assertEqual(followup.new_status, Ticket.CLOSED_STATUS)
        self.assertFalse(followup.public)
        self.assertEqual(followup.user, self.user)
        self.assertEqual(followup.email_recipients, [])
        self.assertEqual(mail.outbox, [])

    def test_unchanged_status_is_not_recorded(self):
        self._change(title="New title")

        self.assertEqual(self.ticket.title, "New title")
        self.assertFalse(self.ticket.followup_set.exists())

    def test_new_ticket_is_not_recorded_as_a_status_change(self):
        self._save(
            reverse("admin:helpdesk_ticket_add"),
            title="Added",
            queue=self.queue.pk,
            status=Ticket.CLOSED_STATUS,
        )

        self.assertFalse(Ticket.objects.get(title="Added").followup_set.exists())

    def test_closing_again_updates_the_closing_date(self):
        previous_closing = timezone.now() - timedelta(days=90)
        self.ticket.followup_set.create(
            date=previous_closing, new_status=Ticket.CLOSED_STATUS
        )

        self._change(status=Ticket.CLOSED_STATUS)

        closed_at = with_closed_at(Ticket.objects.all()).get().closed_at
        self.assertGreater(closed_at, previous_closing + timedelta(days=89))
