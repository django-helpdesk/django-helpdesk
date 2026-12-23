from django.test import TestCase, override_settings
from django.test.client import Client
from django.urls import reverse

from helpdesk.models import Queue, Ticket


class PublicActionsTestCase(TestCase):
    """
    Tests for public actions:
    - View a ticket
    - Add a followup
    - Close resolved case
    """

    def setUp(self):
        """
        Create a queue & ticket we can use for later tests.
        """
        self.queue = Queue.objects.create(
            title="Queue 1",
            slug="q",
            allow_public_submission=True,
            new_ticket_cc="new.public@example.com",
            updated_ticket_cc="update.public@example.com",
        )
        self.ticket = Ticket.objects.create(
            title="Test Ticket",
            queue=self.queue,
            submitter_email="test.submitter@example.com",
            description="This is a test ticket.",
        )

        self.client = Client()

    @override_settings(HELPDESK_VIEW_A_TICKET_PUBLIC=False)
    def test_public_view_ticket_without_key_when_lookup_disabled(self):
        response = self.client.get(
            reverse("helpdesk:public_view"),
            {
                "ticket": self.ticket.ticket_for_url,
                "email": self.ticket.submitter_email,
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertTemplateNotUsed(response, "helpdesk/public_view_form.html")
        self.assertTemplateNotUsed(response, "helpdesk/public_view_ticket.html")

    @override_settings(HELPDESK_VIEW_A_TICKET_PUBLIC=True)
    def test_public_view_ticket(self):
        # Without a key, the public lookup form is shown without ticket details.
        response = self.client.get(
            "{}?ticket={}&email={}".format(
                reverse("helpdesk:public_view"),
                self.ticket.ticket_for_url,
                "test.submitter@example.com",
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "helpdesk/public_view_form.html")
        self.assertTemplateNotUsed(response, "helpdesk/public_view_ticket.html")
        self.assertNotContains(response, self.ticket.title)
        # With a key it works
        response = self.client.get(
            "{}?ticket={}&email={}&key={}".format(
                reverse("helpdesk:public_view"),
                self.ticket.ticket_for_url,
                "test.submitter@example.com",
                self.ticket.secret_key,
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "helpdesk/public_view_ticket.html")

    def test_public_close(self):
        old_status = self.ticket.status
        old_resolution = self.ticket.resolution
        resolution_text = "Resolved by test script"

        ticket = Ticket.objects.get(id=self.ticket.id)

        ticket.status = Ticket.RESOLVED_STATUS
        ticket.resolution = resolution_text
        ticket.save()

        current_followups = ticket.followup_set.all().count()

        response = self.client.post(
            "{}?ticket={}&email={}&key={}".format(
                reverse("helpdesk:public_view"),
                ticket.ticket_for_url,
                "test.submitter@example.com",
                ticket.secret_key,
            ),
            {"close": ""},
        )

        ticket = Ticket.objects.get(id=self.ticket.id)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], ticket.ticket_url)
        self.assertTemplateNotUsed(response, "helpdesk/public_view_form.html")
        self.assertEqual(ticket.status, Ticket.CLOSED_STATUS)
        self.assertEqual(ticket.resolution, resolution_text)
        self.assertEqual(current_followups + 1, ticket.followup_set.all().count())

        ticket.resolution = old_resolution
        ticket.status = old_status
        ticket.save()

    def test_public_comment_update(self):
        self.client = Client(enforce_csrf_checks=True)
        url = self.ticket.ticket_url
        self.client.get(url)
        csrf_token = self.client.cookies["csrftoken"].value
        response = self.client.post(
            url,
            {
                "csrfmiddlewaretoken": csrf_token,
                "mail": self.ticket.submitter_email,
                "key": self.ticket.secret_key,
                "public": "1",
                "comment": "Public followup test",
                "new_status": self.ticket.status,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            self.ticket.followup_set.filter(comment="Public followup test").exists()
        )

    def test_public_update_rejects_invalid_key(self):
        response = self.client.post(
            self.ticket.ticket_url.replace(self.ticket.secret_key, "invalid-key"),
            {"comment": "Unauthorized update", "new_status": self.ticket.status},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.ticket.followup_set.exists())

    def test_public_update_rejects_invalid_status(self):
        response = self.client.post(
            self.ticket.ticket_url,
            {"comment": "Invalid status update", "new_status": "invalid"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.ticket.followup_set.exists())
