from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from helpdesk.models import FollowUp, Queue, Ticket, TicketCC


class StateChangingGetTests(TestCase):
    """Ticket actions only run on POST with a CSRF token, so a link or an
    image URL in a ticket cannot trigger them."""

    def setUp(self):
        self.queue = Queue.objects.create(
            title="Support", slug="support", allow_public_submission=True
        )
        self.ticket = Ticket.objects.create(
            title="Printer jam",
            queue=self.queue,
            submitter_email="customer@example.com",
            description="Hello ![x](?take)",
        )
        self.url = reverse("helpdesk:view", args=[self.ticket.id])
        self.admin = get_user_model().objects.create_superuser(
            "admin", "admin@example.com", "pass"
        )
        self.client.force_login(self.admin)

    def csrf_client(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        return client

    def test_get_on_the_ticket_page_changes_nothing(self):
        self.ticket.status = Ticket.RESOLVED_STATUS
        self.ticket.save()

        for query in ("?take", "?subscribe", "?close"):
            with self.subTest(query=query):
                response = self.client.get(self.url + query)
                self.assertEqual(response.status_code, 200)

        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.assigned_to)
        self.assertEqual(self.ticket.status, Ticket.RESOLVED_STATUS)
        self.assertFalse(TicketCC.objects.filter(ticket=self.ticket).exists())
        self.assertFalse(self.ticket.followup_set.exists())

    def test_hold_and_unhold_refuse_get(self):
        for name in ("hold", "unhold"):
            with self.subTest(name=name):
                response = self.client.get(
                    reverse(f"helpdesk:{name}", args=[self.ticket.id])
                )
                self.assertEqual(response.status_code, 405)
        self.ticket.refresh_from_db()
        self.assertFalse(self.ticket.on_hold)

    def test_followup_delete_refuses_get(self):
        followup = FollowUp.objects.create(ticket=self.ticket, title="Keep me")
        url = reverse("helpdesk:followup_delete", args=[self.ticket.id, followup.id])

        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertTrue(FollowUp.objects.filter(id=followup.id).exists())

    def test_followup_delete_is_bound_to_the_ticket(self):
        other = Ticket.objects.create(title="Other", queue=self.queue)
        followup = FollowUp.objects.create(ticket=other, title="Keep me")
        url = reverse("helpdesk:followup_delete", args=[self.ticket.id, followup.id])

        self.assertEqual(self.client.post(url).status_code, 404)
        self.assertTrue(FollowUp.objects.filter(id=followup.id).exists())

    def test_post_without_csrf_token_is_refused(self):
        followup = FollowUp.objects.create(ticket=self.ticket, title="Keep me")
        client = self.csrf_client()

        for url, data in (
            (self.url, {"take": "1"}),
            (reverse("helpdesk:hold", args=[self.ticket.id]), {}),
            (
                reverse("helpdesk:followup_delete", args=[self.ticket.id, followup.id]),
                {},
            ),
        ):
            with self.subTest(url=url):
                self.assertEqual(client.post(url, data).status_code, 403)

        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.assigned_to)
        self.assertFalse(self.ticket.on_hold)
        self.assertTrue(FollowUp.objects.filter(id=followup.id).exists())

    def test_ticket_page_offers_the_actions_as_post_forms(self):
        self.ticket.status = Ticket.RESOLVED_STATUS
        self.ticket.resolution = "Fixed"
        self.ticket.save()

        response = self.client.get(self.url)

        self.assertContains(response, 'id="takeTicketForm" method="post"')
        self.assertContains(response, 'form="takeTicketForm"')
        self.assertContains(response, 'name="close"')
        self.assertNotContains(response, 'href="?take"')
        self.assertNotContains(response, 'href="?close"')


class PublicCloseTests(TestCase):
    def setUp(self):
        queue = Queue.objects.create(title="Support", slug="support")
        self.ticket = Ticket.objects.create(
            title="Printer jam",
            queue=queue,
            submitter_email="customer@example.com",
            status=Ticket.RESOLVED_STATUS,
            resolution="Fixed",
        )

    def test_get_does_not_close_the_ticket(self):
        response = self.client.get(self.ticket.ticket_url + "&close=yes")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="close"')
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, Ticket.RESOLVED_STATUS)

    def test_post_without_csrf_token_is_refused(self):
        client = Client(enforce_csrf_checks=True)

        response = client.post(self.ticket.ticket_url, {"close": ""})

        self.assertEqual(response.status_code, 403)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, Ticket.RESOLVED_STATUS)
