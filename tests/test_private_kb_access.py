"""Private knowledge base categories stay out of reach outside the KB pages.

A category that is not public is reserved to users who can access its queue.
"""

from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from helpdesk import settings as helpdesk_settings
from helpdesk.models import KBCategory, KBItem, Queue, Ticket

SECRET = "Private runbook"


class PrivateKBAccessTests(TestCase):
    def setUp(self):
        patcher = mock.patch.object(
            helpdesk_settings, "HELPDESK_ENABLE_PER_QUEUE_STAFF_PERMISSION", True
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.queue = Queue.objects.create(
            title="Support", slug="support", allow_public_submission=True
        )
        private_queue = Queue.objects.create(title="Security", slug="security")
        self.public_item = self.create_item("Public answer", self.queue, public=True)
        self.private_item = self.create_item(SECRET, private_queue, public=False)

        self.customer = get_user_model().objects.create(username="customer")
        self.outsider = self.create_agent("outsider", self.queue)
        self.insider = self.create_agent("insider", self.queue, private_queue)
        self.ticket = Ticket.objects.create(title="Ticket", queue=self.queue)

    def create_item(self, title, queue, public):
        category = KBCategory.objects.create(
            name=title, title=title, slug=queue.slug, queue=queue, public=public
        )
        return KBItem.objects.create(
            category=category, title=title, question="Q", answer="A"
        )

    def create_agent(self, username, *queues):
        user = get_user_model().objects.create(username=username, is_staff=True)
        for queue in queues:
            codename = queue.permission_name.split(".")[1]
            user.user_permissions.add(Permission.objects.get(codename=codename))
        return user

    def vote(self, item):
        return self.client.post(reverse("helpdesk:kb_vote", args=[item.pk, "up"]))

    def set_kbitem(self, item):
        return self.client.post(
            reverse("helpdesk:mass_update"),
            {"ticket_id": [self.ticket.pk], "action": f"kbitem_{item.pk}"},
        )

    def test_vote_is_refused_without_access_to_the_category(self):
        for user in (self.customer, self.outsider):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertEqual(self.vote(self.private_item).status_code, 404)
        self.private_item.refresh_from_db()
        self.assertEqual(self.private_item.votes, 0)

    def test_vote_is_accepted_with_access_to_the_category(self):
        for user, item in (
            (self.customer, self.public_item),
            (self.insider, self.private_item),
        ):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertEqual(self.vote(item).status_code, 302)
                item.refresh_from_db()
                self.assertEqual(item.votes, 1)

    def test_vote_is_refused_on_a_disabled_item(self):
        KBItem.objects.filter(pk=self.public_item.pk).update(enabled=False)
        self.client.force_login(self.customer)
        self.assertEqual(self.vote(self.public_item).status_code, 404)

    def test_public_forms_do_not_offer_private_items(self):
        for name in ("helpdesk:submit", "helpdesk:submit_iframe"):
            with self.subTest(view=name):
                url = reverse(name)
                response = self.client.get(url, {"kbitem": self.private_item.pk})
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, SECRET)

                response = self.client.get(url, {"kbitem": self.public_item.pk})
                self.assertContains(response, self.public_item.title)

    def test_public_submission_cannot_link_a_private_item(self):
        data = {
            "queue": self.queue.pk,
            "title": "Linked",
            "body": "Body",
            "submitter_email": "customer@example.com",
            "priority": 3,
        }
        for item, expected in (
            (self.private_item, None),
            (self.public_item, self.public_item),
        ):
            with self.subTest(item=item.title):
                Ticket.objects.filter(title="Linked").delete()
                response = self.client.post(
                    reverse("helpdesk:submit"), {**data, "kbitem": item.pk}
                )
                self.assertEqual(response.status_code, 302)
                self.assertEqual(Ticket.objects.get(title="Linked").kbitem, expected)

    def test_staff_form_offers_private_items_to_allowed_staff_only(self):
        url = reverse("helpdesk:submit")
        for user, offered in ((self.outsider, False), (self.insider, True)):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.get(
                    url, {"kbitem": self.private_item.pk}, follow=True
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(SECRET in response.content.decode(), offered)

    def test_ticket_list_names_private_items_to_allowed_staff_only(self):
        for user, offered in ((self.outsider, False), (self.insider, True)):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.get(reverse("helpdesk:list"))
                self.assertContains(response, self.public_item.title)
                self.assertEqual(SECRET in response.content.decode(), offered)

    def test_dashboard_lists_team_tickets_of_accessible_queues_only(self):
        for title, queue in (
            ("Reachable ticket", self.queue),
            ("Hidden ticket", self.private_item.category.queue),
        ):
            Ticket.objects.create(title=title, queue=queue, kbitem=self.public_item)
        team = mock.Mock()
        team.is_member.return_value = True

        with mock.patch.object(
            helpdesk_settings, "HELPDESK_KBITEM_TEAM_GETTER", return_value=team
        ):
            for user, offered in ((self.outsider, False), (self.insider, True)):
                with self.subTest(user=user.username):
                    self.client.force_login(user)
                    response = self.client.get(reverse("helpdesk:dashboard"))
                    self.assertContains(response, "Reachable ticket")
                    self.assertEqual(
                        "Hidden ticket" in response.content.decode(), offered
                    )

    def test_bulk_update_cannot_link_a_private_item(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.set_kbitem(self.private_item).status_code, 404)
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.kbitem)

        self.client.force_login(self.insider)
        self.assertEqual(self.set_kbitem(self.private_item).status_code, 302)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.kbitem, self.private_item)

    def edit_ticket(self, item):
        return self.client.post(
            reverse("helpdesk:edit", args=[self.ticket.pk]),
            {
                "queue": self.queue.pk,
                "title": "Edited",
                "priority": 3,
                "kbitem": item.pk,
            },
        )

    def test_edit_form_offers_private_items_to_allowed_staff_only(self):
        url = reverse("helpdesk:edit", args=[self.ticket.pk])
        for user, offered in ((self.outsider, False), (self.insider, True)):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.get(url)
                self.assertContains(response, self.public_item.title)
                self.assertEqual(SECRET in response.content.decode(), offered)

    def test_edit_form_cannot_link_a_private_item(self):
        self.client.force_login(self.outsider)
        response = self.edit_ticket(self.private_item)
        self.assertIn("kbitem", response.context["form"].errors)
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.kbitem)

        self.client.force_login(self.insider)
        self.assertEqual(self.edit_ticket(self.private_item).status_code, 302)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.kbitem, self.private_item)

    def test_edit_form_keeps_the_linked_private_item(self):
        Ticket.objects.filter(pk=self.ticket.pk).update(kbitem=self.private_item)
        self.client.force_login(self.outsider)
        self.assertEqual(self.edit_ticket(self.private_item).status_code, 302)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.title, "Edited")
        self.assertEqual(self.ticket.kbitem, self.private_item)

    def test_user_tickets_api_names_accessible_items_only(self):
        for user, item, expected in (
            (self.customer, self.private_item, ""),
            (self.customer, self.public_item, self.public_item.title),
            (self.insider, self.private_item, SECRET),
        ):
            with self.subTest(user=user.username, item=item.title):
                user.email = "submitter@example.com"
                user.save()
                Ticket.objects.filter(pk=self.ticket.pk).update(
                    submitter_email=user.email, kbitem=item
                )
                self.client.force_login(user)
                results = self.client.get("/api/user_tickets/").json()["results"]
                self.assertEqual([t["kbitem"] for t in results], [expected])
