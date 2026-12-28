from datetime import UTC, datetime

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from helpdesk import update_ticket as update_ticket_module
from helpdesk.models import Queue, Ticket
from helpdesk.update_ticket import expand_comment_variables, update_ticket


class CommentVariablesTests(TestCase):
    def setUp(self):
        self.queue = Queue.objects.create(
            title="Support", slug="support", allow_public_submission=True
        )
        self.ticket = Ticket.objects.create(
            title="O'Brien & Sons",
            queue=self.queue,
            submitter_email="customer@example.com",
        )
        self.staff = get_user_model().objects.create_user(
            "agent", "agent@example.com", "pass", is_staff=True
        )

    def expand(self, comment):
        return expand_comment_variables(comment, self.ticket)

    def test_documented_variables_are_replaced(self):
        for comment, expected in (
            ("Re {{ ticket.title }}!", "Re O'Brien & Sons!"),
            ("{{ticket.ticket}}", self.ticket.ticket),
            ("{{ queue.title }}", "Support"),
            ("{{ ticket.queue.title }}", "Support"),
            ("{{ ticket.unknown }}", ""),
            ("{{ ticket.merged_to.ticket }}", ""),
        ):
            with self.subTest(comment=comment):
                self.assertEqual(self.expand(comment), expected)

    @override_settings(TIME_ZONE="Europe/Paris", USE_TZ=True, LANGUAGE_CODE="en-us")
    def test_dates_are_localized(self):
        self.ticket.created = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
        self.assertEqual(self.expand("{{ ticket.created }}"), "Jan. 2, 2026, 1 p.m.")

    def test_other_expressions_are_left_as_typed(self):
        for comment in (
            '{{ ticket.title|center:"5000" }}',
            "{{ ticket.title|upper }}",
            "{% if ticket %}x{% endif %}",
            "{# note #}",
            "{{ ticket }}",
            "{{ unknown.title }}",
            "{{ unclosed",
        ):
            with self.subTest(comment=comment):
                self.assertEqual(self.expand(comment), comment)

    def test_values_are_not_expanded_again(self):
        self.ticket.title = "{{ queue.title }}"
        self.assertEqual(self.expand("{{ ticket.title }}"), "{{ queue.title }}")

    def test_expansion_is_bounded(self):
        limit = update_ticket_module.COMMENT_VARIABLES_MAX_LENGTH
        self.ticket.description = "x" * (limit // 2)
        comment = self.expand("{{ ticket.description }}" * 5)
        self.assertEqual(comment.count("x"), limit)
        self.assertEqual(comment.count("{{ ticket.description }}"), 3)

    def test_staff_comment_is_expanded(self):
        followup = update_ticket(
            self.staff, self.ticket, comment="Re {{ ticket.title }}"
        )
        self.assertEqual(followup.comment, "Re O'Brien & Sons")

    def test_public_comment_is_stored_as_typed(self):
        comment = '{{ ticket.title }} {{ ticket.title|center:"5000" }}'
        response = self.client.post(self.ticket.ticket_url, {"comment": comment})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.ticket.followup_set.get().comment, comment)

    def test_staff_view_expands_the_comment(self):
        self.client.force_login(self.staff)
        self.client.post(
            reverse("helpdesk:update", args=[self.ticket.id]),
            {
                "comment": "Re {{ ticket.title }}",
                "title": self.ticket.title,
                "queue": self.queue.id,
                "priority": self.ticket.priority,
                "new_status": self.ticket.status,
                "submitter_email": self.ticket.submitter_email,
                "public": "1",
            },
        )
        self.assertEqual(self.ticket.followup_set.get().comment, "Re O'Brien & Sons")
